#!/usr/bin/env python3
"""
Clean-room ephemeral composable workspace sandbox (pure Python stdlib, zero Docker).

Inspired by sub-60ms stateful agent sandboxes ("composable computers"), this module
implements isolated local workspaces using a content-addressed read-only blob store,
hardlink copy-on-write (CoW) snapshots/clones/forks/rollbacks, a pre-warmed sandbox
pool, strict path-traversal and symlink/reparse-point guards, allowlist-based CPU-only
and secret-scrubbing execution environments, bounded subprocess capture with optional
Win32 Job Object limits (or POSIX rlimits), and a SQLite WAL lifecycle ledger.

Constraints honored:
- Zero Docker or container daemon dependency (native Win32 / POSIX filesystem + stdlib).
- Zero GPU / zero AI VRAM usage (CPU-only scrubbed execution environment, vram_mb=0.0).
- Clean-room implementation using only the Python 3.11+ standard library.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import dataclasses
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

if os.name == "nt":
    import _winapi
    import msvcrt

SCHEMA_VERSION = "1"
IS_WINDOWS = os.name == "nt"
FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
MAX_HARDLINKS_PER_BLOB = 900  # Margin below NTFS 1,023-link limit.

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

SECRET_NAME_RE = re.compile(
    r"(?i)(?:"
    r"(?:^|_)(?:key|apikey|token|secret|pass|password|passwd|pwd|cred|credential|credentials|"
    r"auth|authorization|cookie|cookies|session|sessionid|bearer|private|cert|pem|dsn|webhook|"
    r"pat|sid|signature|jwt|oauth|access_key|secret_key|client_secret|connection_string)(?:$|_)"
    r"|(?:api|auth|access|secret|private|client|db|smtp|pg|redis|mongo|bot|session|my)"
    r"_?(?:key|token|secret|pass|passwd|pwd|cred|credential)"
    r")"
)

SECRET_PREFIX_RE = re.compile(
    r"(?i)^(?:AWS_|AZURE_|GCP_|GOOGLE_API|GOOGLE_APPLICATION|OPENAI_|ANTHROPIC_|GEMINI_|"
    r"HF_|HUGGINGFACE_|GH_|GITHUB_|GITLAB_|CLOUDFLARE_|CF_|VERCEL_|STRIPE_|TWILIO_|"
    r"SLACK_|DISCORD_|SENDGRID_|OPENROUTER_|PERPLEXITY_|GROK_|XAI_|MISTRAL_|COHERE_|"
    r"FIRECRAWL_|TAVILY_|NOTION_|DATABASE_URL|REDIS_URL|MONGO_URL|PGPASSWORD)"
)

PROXY_ENV_RE = re.compile(r"(?i)^(?:https?|socks[45]?|all|no|ftp|wss?)_proxy$")

SANDBOX_PROTECTED_DIR_ENV_KEYS = frozenset(
    {
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CACHE_HOME",
    }
)

WIN_INVALID_NAME_CHARS = frozenset('<>:"|?*')

SECRET_VALUE_RE = re.compile(
    r"(?:"
    r"\bsk-[A-Za-z0-9_\-]{16,}\b"
    r"|\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b"
    r"|\bghp_[A-Za-z0-9]{16,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{16,}\b"
    r"|\bglpat-[A-Za-z0-9_\-]{16,}\b"
    r"|\bhf_[A-Za-z0-9]{16,}\b"
    r"|\br8_[A-Za-z0-9]{16,}\b"
    r"|\btvly-[A-Za-z0-9\-]{16,}\b"
    r"|\bfc-[A-Za-z0-9]{16,}\b"
    r"|\bAIza[0-9A-Za-z_\-]{25,}\b"
    r"|\bya29\.[0-9A-Za-z_\-\.]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[0-9A-Za-z\-]{16,}\b"
    r"|\bxai-[0-9A-Za-z\-]{16,}\b"
    r"|\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\b"
    r"|(?i:^bearer\s+\S{12,})"
    r"|(?i:^basic\s+[A-Za-z0-9+/=]{12,})"
    r"|://[^:/@\s]+:[^@\s]+@"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r")"
)

CPU_ONLY_ENV_OVERRIDES: Dict[str, str] = {
    "CUDA_VISIBLE_DEVICES": "",
    "NVIDIA_VISIBLE_DEVICES": "void",
    "GGML_CUDA_DISABLE": "1",
    "GGML_CUDA_NO_PINNED": "1",
    "HIP_VISIBLE_DEVICES": "",
    "ROCR_VISIBLE_DEVICES": "",
    "ONEAPI_DEVICE_SELECTOR": "opencl:cpu",
    "OPENCL_DEVICE_FILTER": "cpu",
    "JAX_PLATFORMS": "cpu",
    "TF_FORCE_GPU_ALLOW_GROWTH": "false",
    "PYTORCH_ENABLE_MPS_FALLBACK": "0",
    "USE_GPU": "0",
    "NO_COLOR": "1",
}

VALID_COW_MODES = frozenset({"hardlink_readonly", "copy"})


class SandboxError(RuntimeError):
    """Base exception for composable sandbox operations."""


class SandboxSecurityError(SandboxError):
    """Raised on path traversal, symlink/reparse escape, or secret leakage violations."""


class SandboxBudgetError(SandboxError):
    """Raised when a sandbox operation exceeds configured resource budgets."""


class SandboxNotFoundError(SandboxError):
    """Raised when a sandbox or snapshot identifier does not exist."""


class SandboxIntegrityError(SandboxError):
    """Raised when content-addressed blob or snapshot manifest verification fails."""


@dataclasses.dataclass(frozen=True)
class ResourceBudget:
    """Explicit resource limits attached to each composable sandbox."""

    max_files: int = 10_000
    max_bytes: int = 128 * 1024 * 1024
    max_file_bytes: int = 32 * 1024 * 1024
    max_timeout_s: float = 10.0
    max_output_bytes: int = 1 * 1024 * 1024
    max_memory_mb: int = 512
    max_active_processes: int = 16
    max_concurrent_sandboxes: int = 64
    max_snapshots: int = 128
    cpu_only: bool = True
    strip_proxy_env: bool = True

    def validate(self) -> None:
        for field_name in (
            "max_files",
            "max_bytes",
            "max_file_bytes",
            "max_output_bytes",
            "max_memory_mb",
            "max_active_processes",
            "max_concurrent_sandboxes",
            "max_snapshots",
        ):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"{field_name} must be an int")
        if self.max_files < 1:
            raise ValueError("max_files must be >= 1")
        if self.max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        if self.max_file_bytes < 1 or self.max_file_bytes > self.max_bytes:
            raise ValueError("max_file_bytes must be in [1, max_bytes]")
        if isinstance(self.max_timeout_s, bool) or not isinstance(self.max_timeout_s, (int, float)):
            raise ValueError("max_timeout_s must be a finite number > 0")
        if not math.isfinite(float(self.max_timeout_s)) or float(self.max_timeout_s) <= 0.0:
            raise ValueError("max_timeout_s must be a finite number > 0")
        if self.max_output_bytes < 1:
            raise ValueError("max_output_bytes must be >= 1")
        if self.max_memory_mb < 0:
            raise ValueError("max_memory_mb must be >= 0")
        if self.max_active_processes < 1:
            raise ValueError("max_active_processes must be >= 1")
        if self.max_concurrent_sandboxes < 1:
            raise ValueError("max_concurrent_sandboxes must be >= 1")
        if self.max_snapshots < 1:
            raise ValueError("max_snapshots must be >= 1")

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SandboxHandle:
    """Reference to an isolated composable workspace."""

    sandbox_id: str
    workspace_path: Path
    tmp_path: Path
    parent_id: Optional[str]
    base_snapshot_id: Optional[str]
    cow_mode: str
    budget: ResourceBudget
    provision_ms: float
    from_warm_pool: bool = False


@dataclasses.dataclass(frozen=True)
class SnapshotReceipt:
    """Receipt returned when an immutable content-addressed snapshot is sealed."""

    snapshot_id: str
    source_sandbox_id: str
    parent_snapshot_id: Optional[str]
    label: Optional[str]
    file_count: int
    total_bytes: int
    unique_blobs: int
    dedup_blobs: int
    snapshot_ms: float
    manifest_sha256: str
    manifest_path: str
    vram_mb: float = 0.0
    docker_used: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ExecReceipt:
    """Receipt returned after executing a command inside a sandbox."""

    exec_id: int
    sandbox_id: str
    argv: List[str]
    exit_code: Optional[int]
    timed_out: bool
    duration_ms: float
    stdout: str
    stderr: str
    stdout_bytes: int
    stderr_bytes: int
    output_truncated: bool
    scrubbed_env_count: int
    cpu_only: bool
    cuda_visible_devices: str
    memory_limit_mb: int
    memory_enforced: str
    symlink_violation: bool
    disk_budget_ok: bool
    file_count_after: int
    total_bytes_after: int
    ok: bool
    error: Optional[str]
    receipt_sha256: str
    vram_mb: float = 0.0
    docker_used: bool = False
    blob_tamper_violation: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


def _now_ns() -> int:
    return time.time_ns()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    if IS_WINDOWS:
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def _assert_not_reparse(path: Path) -> os.stat_result:
    st = os.lstat(path)
    if _is_reparse_or_symlink(st):
        raise SandboxSecurityError(f"symlink or reparse point rejected: {path}")
    return st


def _validate_rel_parts(rel_path: str) -> List[str]:
    if not isinstance(rel_path, str):
        raise SandboxSecurityError("relative path must be a string")
    if "\x00" in rel_path:
        raise SandboxSecurityError("null byte in path rejected")
    if any(ord(ch) < 32 for ch in rel_path):
        raise SandboxSecurityError(f"control character in path rejected: {rel_path!r}")
    raw = rel_path.replace("\\", "/")
    if not raw.strip() or raw.strip() in (".", "./"):
        raise SandboxSecurityError(f"empty or root-only relative path rejected: {rel_path!r}")
    if raw.startswith("/") or raw.startswith("//"):
        raise SandboxSecurityError(f"absolute or UNC path rejected: {rel_path!r}")
    if raw.endswith("/") or raw.endswith("/."):
        raise SandboxSecurityError(f"trailing slash or dot-segment rejected: {rel_path!r}")
    # Reject drive letters or alternate data streams (Windows ADS uses ':').
    if ":" in raw:
        raise SandboxSecurityError(f"colon/drive/ADS path rejected: {rel_path!r}")
    parts: List[str] = []
    for seg in raw.split("/"):
        if seg == "" or seg == ".":
            continue
        if seg == "..":
            raise SandboxSecurityError(f"path traversal component '..' rejected: {rel_path!r}")
        if any(ch in WIN_INVALID_NAME_CHARS for ch in seg):
            raise SandboxSecurityError(f"invalid filename character rejected: {seg!r}")
        if seg.endswith(".") or seg.endswith(" "):
            raise SandboxSecurityError(f"ambiguous trailing dot/space rejected: {seg!r}")
        stem = seg.split(".", 1)[0].upper()
        if stem in WIN_RESERVED_NAMES:
            raise SandboxSecurityError(f"reserved device filename rejected: {seg!r}")
        parts.append(seg)
    if not parts:
        raise SandboxSecurityError(f"relative path resolved to empty components: {rel_path!r}")
    return parts


def resolve_sandbox_path(root: Path, rel_path: str, *, allow_root: bool = False) -> Tuple[Path, str]:
    """
    Resolve a relative path strictly inside root, rejecting traversal, absolute paths,
    drive prefixes, ADS streams, reserved device names, and any symlink/reparse point.
    """
    root_resolved = root.resolve(strict=True)
    if allow_root and (rel_path is None or str(rel_path).strip() in ("", ".", "./")):
        _assert_not_reparse(root_resolved)
        return root_resolved, "."

    parts = _validate_rel_parts(rel_path)
    cur = root_resolved
    for seg in parts:
        cur = cur / seg
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            # Remaining components do not yet exist; break after checking containment.
            break
        if _is_reparse_or_symlink(st):
            raise SandboxSecurityError(f"symlink or reparse point rejected at {cur}")

    candidate = root_resolved.joinpath(*parts)
    candidate_resolved = candidate.resolve(strict=False)
    root_norm = os.path.normcase(str(root_resolved))
    cand_norm = os.path.normcase(str(candidate_resolved))
    if os.path.commonpath([root_norm, cand_norm]) != root_norm:
        raise SandboxSecurityError(f"path escapes sandbox root: {rel_path!r}")
    if cand_norm == root_norm:
        raise SandboxSecurityError(f"path must refer to an entry inside sandbox: {rel_path!r}")
    return candidate_resolved, "/".join(parts)


def is_secret_env_name(name: str) -> bool:
    """Return True if an environment variable name resembles a credential or secret."""
    if not name:
        return True
    if SECRET_PREFIX_RE.search(name):
        return True
    if SECRET_NAME_RE.search(name):
        return True
    return False


def contains_secret_value(value: str) -> bool:
    """Return True if a value matches known credential/private-key token signatures."""
    if not value:
        return False
    return bool(SECRET_VALUE_RE.search(value))


def scrub_environment(
    base_env: Optional[Dict[str, str]] = None,
    *,
    sandbox_tmp: Path,
    sandbox_home: Path,
    extra_env: Optional[Dict[str, str]] = None,
    cpu_only: bool = True,
    strip_proxy_env: bool = True,
) -> Tuple[Dict[str, str], List[str]]:
    """
    Construct a minimal allowlisted subprocess environment scrubbed of secrets,
    proxies, host temp/home paths, and GPU visibility.
    """
    source = dict(os.environ if base_env is None else base_env)
    clean: Dict[str, str] = {}
    scrubbed: List[str] = []

    for key, val in source.items():
        ku = key.upper()
        if strip_proxy_env and PROXY_ENV_RE.match(key):
            scrubbed.append(key)
            continue
        if is_secret_env_name(key) or contains_secret_value(val):
            scrubbed.append(key)
            continue
        if ku in SAFE_BASE_ENV_KEYS:
            clean[key] = val
        else:
            scrubbed.append(key)

    tmp_str = str(sandbox_tmp)
    home_str = str(sandbox_home)
    clean["TEMP"] = tmp_str
    clean["TMP"] = tmp_str
    clean["TMPDIR"] = tmp_str
    clean["HOME"] = home_str
    clean["USERPROFILE"] = home_str
    clean["APPDATA"] = str(sandbox_home / "appdata")
    clean["LOCALAPPDATA"] = str(sandbox_home / "localappdata")
    clean["XDG_CACHE_HOME"] = str(sandbox_home / "cache")
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    clean["PYTHONUTF8"] = "1"
    clean["PYTHONIOENCODING"] = "utf-8"

    if extra_env:
        for key, val in extra_env.items():
            if not isinstance(key, str) or not isinstance(val, str):
                raise SandboxSecurityError("extra_env keys and values must be strings")
            ku = key.upper()
            if ku in SANDBOX_PROTECTED_DIR_ENV_KEYS:
                scrubbed.append(key)
                continue
            if strip_proxy_env and PROXY_ENV_RE.match(key):
                scrubbed.append(key)
                continue
            if is_secret_env_name(key) or contains_secret_value(val):
                raise SandboxSecurityError(f"refusing to inject secret-like env var: {key}")
            if cpu_only and ku in CPU_ONLY_ENV_OVERRIDES:
                scrubbed.append(key)
                continue
            clean[key] = val

    if cpu_only:
        clean.update(CPU_ONLY_ENV_OVERRIDES)

    return clean, sorted(set(scrubbed))


def _set_readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD)
    except OSError:
        pass


def _set_writable(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    except OSError:
        pass


def _safe_walk_files(root: Path) -> Tuple[List[Tuple[str, Path, os.stat_result]], List[str]]:
    """
    Iteratively list files and directories under root using lstat without following
    symlinks or Windows reparse points. Returns (files, relative_dirs).
    """
    files: List[Tuple[str, Path, os.stat_result]] = []
    dirs: List[str] = []
    stack: List[Tuple[Path, str]] = [(root, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        _assert_not_reparse(cur_dir)
        with os.scandir(cur_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            entry_path = Path(entry.path)
            st = os.lstat(entry_path)
            if _is_reparse_or_symlink(st):
                raise SandboxSecurityError(f"symlink or reparse point rejected: {entry_path}")
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            if stat.S_ISDIR(st.st_mode):
                dirs.append(rel)
                stack.append((entry_path, rel))
            elif stat.S_ISREG(st.st_mode):
                files.append((rel, entry_path, st))
            else:
                raise SandboxSecurityError(f"unsupported special file rejected: {entry_path}")
    dirs.sort()
    files.sort(key=lambda t: t[0])
    return files, dirs


def _purge_reparse_points(root: Path) -> List[str]:
    """
    Detect and remove any symlinks or Windows reparse points inside root without
    ever traversing into their targets. Returns list of removed relative paths.
    """
    removed: List[str] = []
    stack: List[Tuple[Path, str]] = [(root, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            root_st = os.lstat(cur_dir)
        except FileNotFoundError:
            continue
        if _is_reparse_or_symlink(root_st):
            removed.append(rel_prefix or ".")
            _unlink_link_only(cur_dir)
            continue
        try:
            with os.scandir(cur_dir) as it:
                entries = list(it)
        except FileNotFoundError:
            continue
        for entry in entries:
            entry_path = Path(entry.path)
            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            try:
                st = os.lstat(entry_path)
            except FileNotFoundError:
                continue
            if _is_reparse_or_symlink(st):
                removed.append(rel)
                _unlink_link_only(entry_path)
            elif stat.S_ISDIR(st.st_mode):
                stack.append((entry_path, rel))
    return sorted(removed)


def _unlink_link_only(path: Path) -> None:
    """Remove a symlink or Windows junction without touching its target."""
    if IS_WINDOWS:
        try:
            os.rmdir(path)
            return
        except PermissionError:
            attrs = _kernel32.GetFileAttributesW(str(path))
            if attrs != 0xFFFFFFFF and (attrs & _FILE_ATTRIBUTE_READONLY):
                _kernel32.SetFileAttributesW(str(path), attrs & ~_FILE_ATTRIBUTE_READONLY)
            try:
                os.rmdir(path)
                return
            except OSError:
                pass
        except OSError:
            pass
    os.unlink(path)


def _measure_tree(root: Path) -> Tuple[int, int]:
    files, _ = _safe_walk_files(root)
    return len(files), sum(st.st_size for _, _, st in files)


def _safe_rmtree(
    root: Path,
    *,
    blob_by_ino: Optional[Dict[int, Path]] = None,
) -> None:
    """
    Remove a directory tree without following symlinks/reparse points and while
    safely clearing read-only attributes only long enough to unlink entries.
    """
    if not os.path.lexists(root):
        return
    root_st = os.lstat(root)
    if _is_reparse_or_symlink(root_st):
        _unlink_link_only(root)
        return

    # Post-order DFS so children are removed before parent directories.
    post_dirs: List[Path] = []
    stack: List[Path] = [root]
    while stack:
        cur = stack.pop()
        post_dirs.append(cur)
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except FileNotFoundError:
            continue
        for entry in entries:
            ep = Path(entry.path)
            try:
                st = os.lstat(ep)
            except FileNotFoundError:
                continue
            if _is_reparse_or_symlink(st):
                _unlink_link_only(ep)
            elif stat.S_ISDIR(st.st_mode):
                stack.append(ep)
            else:
                was_ro = not (st.st_mode & stat.S_IWRITE)
                matched_blob = blob_by_ino.get(st.st_ino) if (was_ro and blob_by_ino) else None
                if was_ro:
                    _set_writable(ep)
                try:
                    os.unlink(ep)
                finally:
                    if matched_blob is not None and matched_blob.is_file():
                        _set_readonly(matched_blob)

    for d in reversed(post_dirs):
        try:
            _set_writable(d)
            os.rmdir(d)
        except FileNotFoundError:
            pass


# --- Win32 Job Object support (pure stdlib ctypes) ---

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_CREATE_SUSPENDED = 0x00000004
_CREATE_NO_WINDOW = 0x08000000
_HANDLE_FLAG_INHERIT = 0x00000001
_FILE_ATTRIBUTE_NORMAL = 0x80
_FILE_ATTRIBUTE_READONLY = 0x01


if IS_WINDOWS:
    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION_STRUCT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _kernel32.SetHandleInformation.restype = wintypes.BOOL
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetFileAttributesW.restype = wintypes.DWORD
    _kernel32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    _kernel32.SetFileAttributesW.restype = wintypes.BOOL


class _Win32JobGuard:
    """Best-effort Win32 Job Object attaching kill-on-close, memory, and process limits."""

    def __init__(self, *, memory_mb: int, active_processes: int) -> None:
        self.handle: Optional[int] = None
        self.mode: str = "none"
        if not IS_WINDOWS:
            return
        h = _kernel32.CreateJobObjectW(None, None)
        if not h:
            self.mode = f"unavailable_create_err_{ctypes.get_last_error()}"
            return
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION_STRUCT()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        info.BasicLimitInformation.ActiveProcessLimit = max(1, int(active_processes))
        if memory_mb > 0:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = int(memory_mb) * 1024 * 1024
        info.BasicLimitInformation.LimitFlags = flags
        ok = _kernel32.SetInformationJobObject(
            h,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(h)
            self.mode = f"unavailable_setinfo_err_{err}"
            return
        self.handle = h
        self.mode = "win32_job_object_ready"

    def assign_pid(self, proc_handle: int) -> bool:
        if not IS_WINDOWS or not self.handle:
            return False
        if _kernel32.AssignProcessToJobObject(self.handle, wintypes.HANDLE(proc_handle)):
            self.mode = "win32_job_object"
            return True
        self.mode = f"unavailable_assign_err_{ctypes.get_last_error()}"
        return False

    def terminate(self, exit_code: int = 137) -> None:
        if IS_WINDOWS and self.handle:
            _kernel32.TerminateJobObject(self.handle, exit_code)

    def close(self) -> None:
        if IS_WINDOWS and self.handle:
            _kernel32.CloseHandle(self.handle)
            self.handle = None


def _resolve_win32_executable(argv0: str, env: Dict[str, str]) -> Optional[str]:
    """
    Resolve bare command names against the scrubbed PATH instead of letting
    Windows CreateProcess search the untrusted sandbox working directory.
    """
    if os.path.isabs(argv0) or os.sep in argv0 or (os.altsep and os.altsep in argv0):
        return argv0
    found = shutil.which(argv0, path=env.get("PATH", ""))
    return found if found else None


def _spawn_win32_suspended_in_job(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Dict[str, str],
    job: "_Win32JobGuard",
) -> Tuple[int, Any, Any, str]:
    """
    Spawn a Win32 process CREATE_SUSPENDED with restricted inheritable std handles,
    attach it to the Job Object before a single instruction executes, then resume.
    Returns (process_handle, stdout_stream, stderr_stream, memory_enforced).
    """
    r_out: Optional[int] = None
    w_out: Optional[int] = None
    r_err: Optional[int] = None
    w_err: Optional[int] = None
    h_in: Optional[int] = None
    hp: Optional[int] = None
    ht: Optional[int] = None
    stdout_f: Any = None
    stderr_f: Any = None
    try:
        r_out, w_out = _winapi.CreatePipe(None, 0)
        r_err, w_err = _winapi.CreatePipe(None, 0)
        h_in = _winapi.CreateFile(
            "NUL",
            _winapi.GENERIC_READ,
            3,  # FILE_SHARE_READ | FILE_SHARE_WRITE
            0,
            _winapi.OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL,
            0,
        )
        for ih in (h_in, w_out, w_err):
            if not _kernel32.SetHandleInformation(
                wintypes.HANDLE(ih), _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT
            ):
                raise OSError(ctypes.get_last_error(), "SetHandleInformation failed")

        si = subprocess.STARTUPINFO()
        si.dwFlags |= _winapi.STARTF_USESTDHANDLES
        si.hStdInput = h_in
        si.hStdOutput = w_out
        si.hStdError = w_err
        si.lpAttributeList = {"handle_list": [int(h_in), int(w_out), int(w_err)]}

        exe = _resolve_win32_executable(argv[0], env)
        if exe is None:
            raise FileNotFoundError(errno.ENOENT, f"executable not found on scrubbed PATH: {argv[0]}")
        cmdline = subprocess.list2cmdline(list(argv))
        hp, ht, _, _ = _winapi.CreateProcess(
            exe,
            cmdline,
            None,
            None,
            True,
            _CREATE_SUSPENDED | _CREATE_NO_WINDOW,
            env,
            str(cwd),
            si,
        )
        # Close parent copies of child std handles immediately so EOF works reliably.
        for ch in (h_in, w_out, w_err):
            _winapi.CloseHandle(ch)
        h_in = w_out = w_err = None

        if job.handle:
            if not job.assign_pid(hp):
                _winapi.TerminateProcess(hp, 1)
                raise SandboxError(f"failed to attach Win32 Job Object before resume: {job.mode}")
            enforced = job.mode
        else:
            enforced = job.mode

        prev_suspend = _kernel32.ResumeThread(wintypes.HANDLE(ht))
        if prev_suspend == 0xFFFFFFFF:
            err = ctypes.get_last_error()
            _winapi.TerminateProcess(hp, 1)
            raise OSError(err, "ResumeThread failed")
        _winapi.CloseHandle(ht)
        ht = None

        out_fd = msvcrt.open_osfhandle(r_out, os.O_RDONLY)
        r_out = None
        stdout_f = os.fdopen(out_fd, "rb")
        err_fd = msvcrt.open_osfhandle(r_err, os.O_RDONLY)
        r_err = None
        stderr_f = os.fdopen(err_fd, "rb")

        ret_hp = hp
        hp = None
        return ret_hp, stdout_f, stderr_f, enforced
    except Exception:
        if stdout_f is not None:
            stdout_f.close()
        if stderr_f is not None:
            stderr_f.close()
        if ht is not None:
            _winapi.CloseHandle(ht)
        if hp is not None:
            _winapi.CloseHandle(hp)
        for h in (h_in, w_out, w_err, r_out, r_err):
            if h is not None:
                try:
                    _winapi.CloseHandle(h)
                except OSError:
                    pass
        raise


def _drain_stream_capped(stream: Any, max_bytes: int, sink: Dict[str, Any]) -> None:
    """
    Read all bytes from a subprocess pipe to prevent deadlock, keeping at most
    max_bytes in memory and counting total bytes emitted.
    """
    chunks: List[bytes] = []
    kept = 0
    total = 0
    truncated = False
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            total += len(chunk)
            if kept < max_bytes:
                take = min(len(chunk), max_bytes - kept)
                chunks.append(chunk[:take])
                kept += take
                if take < len(chunk):
                    truncated = True
            else:
                truncated = True
    finally:
        try:
            stream.close()
        except OSError:
            pass
    sink["data"] = b"".join(chunks)
    sink["total"] = total
    sink["truncated"] = truncated


class SandboxManager:
    """
    Manages ephemeral composable local workspaces backed by a read-only
    content-addressed blob store and a SQLite WAL lifecycle ledger.
    """

    def __init__(
        self,
        root_dir: Path | str,
        *,
        default_budget: Optional[ResourceBudget] = None,
    ) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.default_budget = default_budget or ResourceBudget()
        self.default_budget.validate()

        self.blobs_dir = self.root_dir / "store" / "blobs"
        self.snapshots_dir = self.root_dir / "snapshots"
        self.sandboxes_dir = self.root_dir / "sandboxes"
        self.ledger_path = self.root_dir / "ledger.db"

        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.sandboxes_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            str(self.ledger_path),
            timeout=5.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sandboxes (
                    sandbox_id TEXT PRIMARY KEY,
                    parent_id TEXT,
                    base_snapshot_id TEXT,
                    label TEXT,
                    state TEXT NOT NULL,
                    cow_mode TEXT NOT NULL,
                    workspace_path TEXT NOT NULL,
                    created_ns INTEGER NOT NULL,
                    updated_ns INTEGER NOT NULL,
                    provision_ms REAL NOT NULL,
                    budget_json TEXT NOT NULL,
                    cpu_only INTEGER NOT NULL,
                    vram_mb REAL NOT NULL DEFAULT 0.0,
                    meta_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    source_sandbox_id TEXT NOT NULL,
                    parent_snapshot_id TEXT,
                    label TEXT,
                    file_count INTEGER NOT NULL,
                    total_bytes INTEGER NOT NULL,
                    unique_blobs INTEGER NOT NULL,
                    dedup_blobs INTEGER NOT NULL,
                    created_ns INTEGER NOT NULL,
                    snapshot_ms REAL NOT NULL,
                    manifest_sha256 TEXT NOT NULL,
                    manifest_path TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS blob_refs (
                    sandbox_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    PRIMARY KEY (sandbox_id, rel_path)
                );
                CREATE TABLE IF NOT EXISTS blob_meta (
                    sha256 TEXT PRIMARY KEY,
                    size_bytes INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ns INTEGER NOT NULL,
                    sandbox_id TEXT,
                    snapshot_id TEXT,
                    op TEXT NOT NULL,
                    latency_ms REAL NOT NULL,
                    ok INTEGER NOT NULL,
                    detail_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS executions (
                    exec_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ns INTEGER NOT NULL,
                    sandbox_id TEXT NOT NULL,
                    argv_json TEXT NOT NULL,
                    exit_code INTEGER,
                    timed_out INTEGER NOT NULL,
                    duration_ms REAL NOT NULL,
                    stdout_bytes INTEGER NOT NULL,
                    stderr_bytes INTEGER NOT NULL,
                    output_truncated INTEGER NOT NULL,
                    scrubbed_env_count INTEGER NOT NULL,
                    memory_enforced TEXT NOT NULL,
                    symlink_violation INTEGER NOT NULL,
                    disk_budget_ok INTEGER NOT NULL,
                    ok INTEGER NOT NULL,
                    receipt_sha256 TEXT NOT NULL
                );
                """
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            self._conn.commit()

    def _check_open(self) -> None:
        if self._closed:
            raise SandboxError("SandboxManager is closed")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> "SandboxManager":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _blob_path(self, digest: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise SandboxIntegrityError(f"invalid blob digest: {digest!r}")
        return self.blobs_dir / digest[:2] / digest

    def _store_blob_from_file(self, src: Path, expected_sha256: Optional[str] = None) -> Tuple[str, bool]:
        """
        Ensure src bytes exist as an immutable read-only blob in the CAS store.
        Returns (sha256_hex, was_newly_inserted).
        """
        digest = expected_sha256 or _sha256_file(src)
        bpath = self._blob_path(digest)
        if bpath.is_file():
            b_st = os.lstat(bpath)
            self._conn.execute(
                "INSERT OR IGNORE INTO blob_meta(sha256, size_bytes, mtime_ns) VALUES (?, ?, ?)",
                (digest, int(b_st.st_size), int(b_st.st_mtime_ns)),
            )
            return digest, False
        bpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = bpath.parent / f".tmp_{uuid.uuid4().hex}"
        try:
            shutil.copyfile(src, tmp)
            _set_readonly(tmp)
            os.replace(tmp, bpath)
        except OSError:
            if tmp.exists():
                _set_writable(tmp)
                tmp.unlink(missing_ok=True)
            if not bpath.is_file():
                raise
            return digest, False
        b_st = os.lstat(bpath)
        self._conn.execute(
            "INSERT OR REPLACE INTO blob_meta(sha256, size_bytes, mtime_ns) VALUES (?, ?, ?)",
            (digest, int(b_st.st_size), int(b_st.st_mtime_ns)),
        )
        return digest, True

    def _materialize_blob(self, digest: str, dst: Path, *, cow_mode: str) -> str:
        """
        Place blob contents at dst using hardlink CoW or detached copy.
        Falls back to copy when hardlinking hits EXDEV or nears NTFS link limit.
        Returns "hardlink" or "copy".
        """
        bpath = self._blob_path(digest)
        if not bpath.is_file():
            raise SandboxIntegrityError(f"missing content-addressed blob: {digest}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if cow_mode == "hardlink_readonly":
            st = os.lstat(bpath)
            if st.st_nlink < MAX_HARDLINKS_PER_BLOB:
                try:
                    os.link(bpath, dst)
                    return "hardlink"
                except OSError as exc:
                    if exc.errno not in (errno.EXDEV, errno.EMLINK, errno.EPERM):
                        raise
        shutil.copyfile(bpath, dst)
        _set_writable(dst)
        return "copy"

    def _unlink_sandbox_entry_preserving_blob(self, path: Path, blob_sha256: Optional[str]) -> None:
        """
        Unlink a single sandbox file safely. If it shares an MFT record with a
        read-only CAS blob, temporarily lift read-only, unlink the sandbox entry,
        and immediately re-seal the blob before releasing the manager lock.
        """
        if not os.path.lexists(path):
            return
        st = os.lstat(path)
        if _is_reparse_or_symlink(st):
            _unlink_link_only(path)
            return
        was_ro = not (st.st_mode & stat.S_IWRITE)
        if was_ro:
            _set_writable(path)
        try:
            os.unlink(path)
        finally:
            if was_ro and blob_sha256:
                bp = self._blob_path(blob_sha256)
                if bp.is_file():
                    _set_readonly(bp)

    def _build_blob_ino_map(self, digests: Iterable[str]) -> Dict[int, Path]:
        mapping: Dict[int, Path] = {}
        for digest in digests:
            bp = self._blob_path(digest)
            if bp.is_file():
                try:
                    mapping[os.lstat(bp).st_ino] = bp
                except OSError:
                    pass
        return mapping

    def _find_blob_ref(self, sandbox_id: str, norm_rel: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Look up a tracked CAS blob reference for (sandbox_id, norm_rel).
        On Windows, fall back to case-insensitive matching so mixed-case writes
        or deletes never unseal a shared NTFS hardlink without re-sealing it.
        Returns (stored_rel_path, sha256) or (None, None).
        """
        row = self._conn.execute(
            "SELECT rel_path, sha256 FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
            (sandbox_id, norm_rel),
        ).fetchone()
        if row is None and IS_WINDOWS:
            row = self._conn.execute(
                "SELECT rel_path, sha256 FROM blob_refs WHERE sandbox_id = ? AND LOWER(rel_path) = LOWER(?)",
                (sandbox_id, norm_rel),
            ).fetchone()
        if row is None:
            return None, None
        return str(row["rel_path"]), str(row["sha256"])

    def _detach_file_copy(
        self,
        target: Path,
        blob_sha256: Optional[str],
        *,
        keep_readonly: bool,
    ) -> None:
        """
        Atomically replace target with a private copy detached from any shared
        hardlink inode, preserving the read-only seal on the CAS blob.
        """
        data = target.read_bytes()
        tmp = target.parent / f".det_{uuid.uuid4().hex}"
        tombstone = target.parent / f".old_{uuid.uuid4().hex}"
        try:
            with tmp.open("wb") as fh:
                fh.write(data)
            if keep_readonly:
                _set_readonly(tmp)
            os.rename(target, tombstone)
            os.replace(tmp, target)
        except Exception:
            if os.path.lexists(tombstone) and not os.path.lexists(target):
                os.rename(tombstone, target)
            if os.path.lexists(tmp):
                _set_writable(tmp)
                tmp.unlink(missing_ok=True)
            raise
        finally:
            if os.path.lexists(tombstone):
                self._unlink_sandbox_entry_preserving_blob(tombstone, blob_sha256)

    def _isolate_hardlinks_for_exec(self, sandbox_id: str, work: Path) -> int:
        """
        Detach all tracked hardlink CoW files into private read-only copies before
        launching a subprocess so even same-user chmod+write cannot mutate sibling
        sandboxes or content-addressed snapshot blobs.
        """
        rows = self._conn.execute(
            "SELECT rel_path, sha256 FROM blob_refs WHERE sandbox_id = ?",
            (sandbox_id,),
        ).fetchall()
        detached = 0
        to_delete: List[str] = []
        for r in rows:
            rel_path = str(r["rel_path"])
            digest = str(r["sha256"])
            target, _ = resolve_sandbox_path(work, rel_path)
            if os.path.lexists(target):
                st = _assert_not_reparse(target)
                if stat.S_ISREG(st.st_mode):
                    self._detach_file_copy(target, digest, keep_readonly=True)
                    detached += 1
            to_delete.append(rel_path)
        if to_delete:
            self._conn.executemany(
                "DELETE FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
                [(sandbox_id, rel) for rel in to_delete],
            )
            self._conn.commit()
        return detached

    def _audit_blob_refs_integrity(self, sandbox_id: str, work: Path) -> List[str]:
        """Verify tracked CAS blobs remain intact and sealed read-only."""
        rows = self._conn.execute(
            "SELECT rel_path, sha256 FROM blob_refs WHERE sandbox_id = ?",
            (sandbox_id,),
        ).fetchall()
        violations: List[str] = []
        checked: set[str] = set()
        for r in rows:
            rel_path = str(r["rel_path"])
            digest = str(r["sha256"])
            if digest in checked:
                continue
            checked.add(digest)
            bp = self._blob_path(digest)
            if not bp.is_file():
                violations.append(f"{rel_path}:missing_blob")
                continue
            actual = _sha256_file(bp)
            if actual != digest:
                violations.append(f"{rel_path}:digest_mismatch")
            _set_readonly(bp)
        return violations

    def _record_event(
        self,
        op: str,
        *,
        sandbox_id: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        latency_ms: float = 0.0,
        ok: bool = True,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO events(ts_ns, sandbox_id, snapshot_id, op, latency_ms, ok, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now_ns(),
                sandbox_id,
                snapshot_id,
                op,
                round(latency_ms, 4),
                1 if ok else 0,
                _canonical_json(detail or {}),
            ),
        )

    def _get_sandbox_row(self, sandbox_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM sandboxes WHERE sandbox_id = ?",
            (sandbox_id,),
        ).fetchone()
        if row is None:
            raise SandboxNotFoundError(f"sandbox not found: {sandbox_id}")
        if row["state"] == "DESTROYED":
            raise SandboxNotFoundError(f"sandbox already destroyed: {sandbox_id}")
        return row

    def _sandbox_dirs(self, sandbox_id: str) -> Tuple[Path, Path, Path]:
        base = self.sandboxes_dir / sandbox_id
        return base, base / "work", base / "tmp"

    def _row_to_handle(self, row: sqlite3.Row, *, from_warm_pool: bool = False) -> SandboxHandle:
        bdict = json.loads(row["budget_json"])
        budget = ResourceBudget(**bdict)
        base, work, tmp = self._sandbox_dirs(row["sandbox_id"])
        return SandboxHandle(
            sandbox_id=row["sandbox_id"],
            workspace_path=work,
            tmp_path=tmp,
            parent_id=row["parent_id"],
            base_snapshot_id=row["base_snapshot_id"],
            cow_mode=row["cow_mode"],
            budget=budget,
            provision_ms=float(row["provision_ms"]),
            from_warm_pool=from_warm_pool,
        )

    def _count_live_sandboxes(self) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM sandboxes WHERE state IN ('ACTIVE', 'WARM', 'SNAPSHOTTED')"
            ).fetchone()[0]
        )

    def _count_snapshots(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0])

    def _write_bytes_direct(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".w_{uuid.uuid4().hex}"
        try:
            with tmp.open("wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

    def create_sandbox(
        self,
        *,
        files: Optional[Dict[str, bytes | str]] = None,
        label: Optional[str] = None,
        budget: Optional[ResourceBudget] = None,
        cow_mode: str = "hardlink_readonly",
        metadata: Optional[Dict[str, Any]] = None,
        _initial_state: str = "ACTIVE",
    ) -> SandboxHandle:
        """Create a fresh isolated sandbox workspace with optional initial files."""
        t0 = time.perf_counter()
        if cow_mode not in VALID_COW_MODES:
            raise ValueError(f"unsupported cow_mode: {cow_mode!r}")
        eff_budget = budget or self.default_budget
        eff_budget.validate()

        with self._lock:
            self._check_open()
            max_conc = min(self.default_budget.max_concurrent_sandboxes, eff_budget.max_concurrent_sandboxes)
            if self._count_live_sandboxes() >= max_conc:
                raise SandboxBudgetError(
                    f"max_concurrent_sandboxes={max_conc} reached"
                )
            sid = f"sbx_{uuid.uuid4().hex[:16]}"
            base, work, tmp = self._sandbox_dirs(sid)
            home = base / "home"
            work.mkdir(parents=True, exist_ok=False)
            tmp.mkdir(parents=True, exist_ok=False)
            home.mkdir(parents=True, exist_ok=False)

            total_bytes = 0
            file_count = 0
            seen_norm_paths: set[str] = set()
            try:
                if files:
                    for rel, raw_content in sorted(files.items()):
                        data = raw_content.encode("utf-8") if isinstance(raw_content, str) else bytes(raw_content)
                        file_count += 1
                        if file_count > eff_budget.max_files:
                            raise SandboxBudgetError(f"max_files={eff_budget.max_files} exceeded")
                        if len(data) > eff_budget.max_file_bytes:
                            raise SandboxBudgetError(f"max_file_bytes={eff_budget.max_file_bytes} exceeded")
                        total_bytes += len(data)
                        if total_bytes > eff_budget.max_bytes:
                            raise SandboxBudgetError(f"max_bytes={eff_budget.max_bytes} exceeded")
                        target, norm_rel = resolve_sandbox_path(work, rel)
                        fold_key = os.path.normcase(norm_rel)
                        if fold_key in seen_norm_paths:
                            raise SandboxSecurityError(f"case-colliding relative path rejected: {rel!r}")
                        seen_norm_paths.add(fold_key)
                        self._write_bytes_direct(target, data)

                provision_ms = (time.perf_counter() - t0) * 1000.0
                now = _now_ns()
                self._conn.execute(
                    """
                    INSERT INTO sandboxes(
                        sandbox_id, parent_id, base_snapshot_id, label, state, cow_mode,
                        workspace_path, created_ns, updated_ns, provision_ms, budget_json,
                        cpu_only, vram_mb, meta_json
                    ) VALUES (?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?)
                    """,
                    (
                        sid,
                        label,
                        _initial_state,
                        cow_mode,
                        str(work),
                        now,
                        now,
                        round(provision_ms, 4),
                        _canonical_json(eff_budget.to_dict()),
                        1 if eff_budget.cpu_only else 0,
                        _canonical_json(metadata or {}),
                    ),
                )
                self._record_event(
                    "create",
                    sandbox_id=sid,
                    latency_ms=provision_ms,
                    ok=True,
                    detail={"files": file_count, "bytes": total_bytes, "state": _initial_state},
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                _safe_rmtree(base)
                raise
            return SandboxHandle(
                sandbox_id=sid,
                workspace_path=work,
                tmp_path=tmp,
                parent_id=None,
                base_snapshot_id=None,
                cow_mode=cow_mode,
                budget=eff_budget,
                provision_ms=provision_ms,
                from_warm_pool=False,
            )

    def write_file(self, sandbox_id: str, rel_path: str, content: bytes | str) -> Dict[str, Any]:
        """
        Atomically write a file inside a sandbox, breaking any hardlink CoW reference
        so immutable snapshots and sibling sandboxes are never mutated.
        """
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            budget = ResourceBudget(**json.loads(row["budget_json"]))
            if len(data) > budget.max_file_bytes:
                raise SandboxBudgetError(f"max_file_bytes={budget.max_file_bytes} exceeded")

            _, work, _ = self._sandbox_dirs(sandbox_id)
            target, norm_rel = resolve_sandbox_path(work, rel_path)

            cur_files, cur_bytes = _measure_tree(work)
            existing_size = 0
            existed = False
            if os.path.lexists(target):
                st = _assert_not_reparse(target)
                if stat.S_ISDIR(st.st_mode):
                    raise SandboxSecurityError(f"cannot overwrite directory with file: {norm_rel}")
                existing_size = st.st_size
                existed = True

            new_files = cur_files if existed else cur_files + 1
            new_bytes = cur_bytes - existing_size + len(data)
            if new_files > budget.max_files:
                raise SandboxBudgetError(f"max_files={budget.max_files} exceeded")
            if new_bytes > budget.max_bytes:
                raise SandboxBudgetError(f"max_bytes={budget.max_bytes} exceeded")

            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.parent / f".cow_{uuid.uuid4().hex}"
            old_ref_rel, old_blob = self._find_blob_ref(sandbox_id, norm_rel)
            tombstone: Optional[Path] = None
            try:
                with tmp.open("wb") as fh:
                    fh.write(data)
                if existed:
                    # Rename existing file out of the way so target remains populated.
                    tombstone = target.parent / f".old_{uuid.uuid4().hex}"
                    os.rename(target, tombstone)
                os.replace(tmp, target)
            except Exception:
                if tombstone is not None and tombstone.exists() and not os.path.lexists(target):
                    os.rename(tombstone, target)
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
                raise
            finally:
                if tombstone is not None and os.path.lexists(tombstone):
                    self._unlink_sandbox_entry_preserving_blob(tombstone, old_blob)

            if old_ref_rel is not None:
                self._conn.execute(
                    "DELETE FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
                    (sandbox_id, old_ref_rel),
                )
            self._conn.execute(
                "UPDATE sandboxes SET updated_ns = ? WHERE sandbox_id = ?",
                (_now_ns(), sandbox_id),
            )
            self._conn.commit()
            return {
                "sandbox_id": sandbox_id,
                "rel_path": norm_rel,
                "bytes": len(data),
                "sha256": _sha256_bytes(data),
                "cow_detached": old_blob is not None,
            }

    def ensure_writable(self, sandbox_id: str, rel_path: str) -> bool:
        """
        Break a hardlink CoW reference for rel_path so raw subprocesses may mutate
        it in place without touching the immutable snapshot blob. Returns True if detached.
        """
        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            _, work, _ = self._sandbox_dirs(sandbox_id)
            target, norm_rel = resolve_sandbox_path(work, rel_path)
            if not os.path.lexists(target):
                raise SandboxNotFoundError(f"file not found in sandbox: {norm_rel}")
            st = _assert_not_reparse(target)
            if not stat.S_ISREG(st.st_mode):
                raise SandboxSecurityError(f"path is not a regular file: {norm_rel}")
            ref_rel, old_blob = self._find_blob_ref(sandbox_id, norm_rel)
            if old_blob is None and (st.st_mode & stat.S_IWRITE) and st.st_nlink <= 1:
                return False
            self._detach_file_copy(target, old_blob, keep_readonly=False)
            if ref_rel is not None:
                self._conn.execute(
                    "DELETE FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
                    (sandbox_id, ref_rel),
                )
            self._conn.commit()
            return True

    def read_file(self, sandbox_id: str, rel_path: str) -> bytes:
        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            budget = ResourceBudget(**json.loads(row["budget_json"]))
            _, work, _ = self._sandbox_dirs(sandbox_id)
            target, norm_rel = resolve_sandbox_path(work, rel_path)
            if not os.path.lexists(target):
                raise SandboxNotFoundError(f"file not found in sandbox: {norm_rel}")
            st = _assert_not_reparse(target)
            if not stat.S_ISREG(st.st_mode):
                raise SandboxSecurityError(f"path is not a regular file: {norm_rel}")
            if st.st_size > budget.max_file_bytes:
                raise SandboxBudgetError(f"file exceeds max_file_bytes={budget.max_file_bytes}")
            return target.read_bytes()

    def delete_file(self, sandbox_id: str, rel_path: str) -> bool:
        with self._lock:
            self._check_open()
            self._get_sandbox_row(sandbox_id)
            _, work, _ = self._sandbox_dirs(sandbox_id)
            target, norm_rel = resolve_sandbox_path(work, rel_path)
            if not os.path.lexists(target):
                return False
            st = _assert_not_reparse(target)
            if stat.S_ISDIR(st.st_mode):
                raise SandboxSecurityError(f"refusing to delete directory via delete_file: {norm_rel}")
            ref_rel, old_blob = self._find_blob_ref(sandbox_id, norm_rel)
            self._unlink_sandbox_entry_preserving_blob(target, old_blob)
            if ref_rel is not None:
                self._conn.execute(
                    "DELETE FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
                    (sandbox_id, ref_rel),
                )
            self._conn.execute(
                "UPDATE sandboxes SET updated_ns = ? WHERE sandbox_id = ?",
                (_now_ns(), sandbox_id),
            )
            self._conn.commit()
            return True

    def list_files(self, sandbox_id: str) -> List[str]:
        with self._lock:
            self._check_open()
            self._get_sandbox_row(sandbox_id)
            _, work, _ = self._sandbox_dirs(sandbox_id)
            files, _ = _safe_walk_files(work)
            return [rel for rel, _, _ in files]

    def snapshot(
        self,
        sandbox_id: str,
        *,
        label: Optional[str] = None,
        parent_snapshot_id: Optional[str] = None,
    ) -> SnapshotReceipt:
        """
        Capture an immutable content-addressed snapshot of sandbox_id.
        Reuses existing CAS blobs for unchanged files without re-reading them
        when tracked in blob_refs and size/mode match.
        """
        t0 = time.perf_counter()
        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            budget = ResourceBudget(**json.loads(row["budget_json"]))
            max_snaps = min(self.default_budget.max_snapshots, budget.max_snapshots)
            if self._count_snapshots() >= max_snaps:
                raise SandboxBudgetError(f"max_snapshots={max_snaps} reached")
            _, work, _ = self._sandbox_dirs(sandbox_id)
            files, dirs = _safe_walk_files(work)
            if len(files) > budget.max_files:
                raise SandboxBudgetError(f"max_files={budget.max_files} exceeded")

            existing_refs = {
                os.path.normcase(str(r["rel_path"])): (
                    str(r["sha256"]),
                    int(r["size_bytes"]) if r["size_bytes"] is not None else None,
                    int(r["mtime_ns"]) if r["mtime_ns"] is not None else None,
                )
                for r in self._conn.execute(
                    """
                    SELECT br.rel_path, br.sha256, bm.size_bytes, bm.mtime_ns
                    FROM blob_refs br
                    LEFT JOIN blob_meta bm ON bm.sha256 = br.sha256
                    WHERE br.sandbox_id = ?
                    """,
                    (sandbox_id,),
                ).fetchall()
            }

            entries: List[Dict[str, Any]] = []
            total_bytes = 0
            unique_blobs = 0
            dedup_blobs = 0
            for rel, fpath, st in files:
                if st.st_size > budget.max_file_bytes:
                    raise SandboxBudgetError(f"max_file_bytes={budget.max_file_bytes} exceeded: {rel}")
                total_bytes += st.st_size
                if total_bytes > budget.max_bytes:
                    raise SandboxBudgetError(f"max_bytes={budget.max_bytes} exceeded")

                # Fast path: file is still hardlinked to a known immutable blob matching recorded size/mtime.
                ref_info = existing_refs.get(os.path.normcase(rel))
                reused_fast = False
                if ref_info and not (st.st_mode & stat.S_IWRITE):
                    tracked, exp_size, exp_mtime_ns = ref_info
                    if exp_size is not None and exp_mtime_ns is not None:
                        bpath = self._blob_path(tracked)
                        if bpath.is_file():
                            b_st = os.lstat(bpath)
                            if (
                                b_st.st_ino == st.st_ino
                                and b_st.st_dev == st.st_dev
                                and b_st.st_size == st.st_size == exp_size
                                and st.st_mtime_ns == exp_mtime_ns
                                and not (b_st.st_mode & stat.S_IWRITE)
                            ):
                                digest = tracked
                                dedup_blobs += 1
                                reused_fast = True
                if not reused_fast:
                    digest, is_new = self._store_blob_from_file(fpath)
                    if is_new:
                        unique_blobs += 1
                    else:
                        dedup_blobs += 1
                entries.append({"path": rel, "sha256": digest, "size": st.st_size})

            snap_id = f"snp_{uuid.uuid4().hex[:16]}"
            eff_parent = parent_snapshot_id if parent_snapshot_id is not None else row["base_snapshot_id"]
            body_obj = {
                "schema": "composable_sandbox.snapshot.v1",
                "snapshot_id": snap_id,
                "source_sandbox_id": sandbox_id,
                "parent_snapshot_id": eff_parent,
                "label": label,
                "dirs": dirs,
                "files": entries,
                "file_count": len(entries),
                "total_bytes": total_bytes,
            }
            canonical_body = _canonical_json(body_obj)
            manifest_sha = _sha256_bytes(canonical_body.encode("utf-8"))
            envelope = {"manifest_sha256": manifest_sha, "manifest": body_obj}
            manifest_path = self.snapshots_dir / f"{snap_id}.json"
            self._write_bytes_direct(manifest_path, _canonical_json(envelope).encode("utf-8"))
            _set_readonly(manifest_path)

            snapshot_ms = (time.perf_counter() - t0) * 1000.0
            now = _now_ns()
            self._conn.execute(
                """
                INSERT INTO snapshots(
                    snapshot_id, source_sandbox_id, parent_snapshot_id, label,
                    file_count, total_bytes, unique_blobs, dedup_blobs,
                    created_ns, snapshot_ms, manifest_sha256, manifest_path
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snap_id,
                    sandbox_id,
                    eff_parent,
                    label,
                    len(entries),
                    total_bytes,
                    unique_blobs,
                    dedup_blobs,
                    now,
                    round(snapshot_ms, 4),
                    manifest_sha,
                    str(manifest_path),
                ),
            )
            self._record_event(
                "snapshot",
                sandbox_id=sandbox_id,
                snapshot_id=snap_id,
                latency_ms=snapshot_ms,
                ok=True,
                detail={
                    "files": len(entries),
                    "bytes": total_bytes,
                    "unique_blobs": unique_blobs,
                    "dedup_blobs": dedup_blobs,
                },
            )
            self._conn.commit()
            return SnapshotReceipt(
                snapshot_id=snap_id,
                source_sandbox_id=sandbox_id,
                parent_snapshot_id=eff_parent,
                label=label,
                file_count=len(entries),
                total_bytes=total_bytes,
                unique_blobs=unique_blobs,
                dedup_blobs=dedup_blobs,
                snapshot_ms=snapshot_ms,
                manifest_sha256=manifest_sha,
                manifest_path=str(manifest_path),
            )

    def _load_manifest(self, snapshot_id: str, *, verify_blobs: bool = False) -> Dict[str, Any]:
        row = self._conn.execute(
            "SELECT manifest_path, manifest_sha256 FROM snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if row is None:
            raise SandboxNotFoundError(f"snapshot not found: {snapshot_id}")
        mpath = Path(row["manifest_path"])
        if not mpath.is_file():
            raise SandboxIntegrityError(f"snapshot manifest missing: {mpath}")
        envelope = json.loads(mpath.read_text(encoding="utf-8"))
        manifest = envelope["manifest"]
        expected_sha = str(row["manifest_sha256"])
        actual_sha = _sha256_bytes(_canonical_json(manifest).encode("utf-8"))
        if actual_sha != expected_sha or envelope.get("manifest_sha256") != expected_sha:
            raise SandboxIntegrityError(f"snapshot manifest checksum mismatch for {snapshot_id}")
        seen_paths: set[str] = set()
        size_sum = 0
        for fentry in manifest["files"]:
            parts = _validate_rel_parts(fentry["path"])
            fold_key = os.path.normcase("/".join(parts))
            if fold_key in seen_paths:
                raise SandboxIntegrityError(f"duplicate path in manifest: {fentry['path']}")
            seen_paths.add(fold_key)
            fsize = int(fentry["size"])
            if fsize < 0:
                raise SandboxIntegrityError(f"negative file size in manifest: {fentry['path']}")
            size_sum += fsize
            bp = self._blob_path(fentry["sha256"])
            if not bp.is_file():
                raise SandboxIntegrityError(f"missing blob {fentry['sha256']} for {fentry['path']}")
            if verify_blobs:
                if bp.stat().st_size != fsize:
                    raise SandboxIntegrityError(f"blob size mismatch for {fentry['path']}")
                if _sha256_file(bp) != fentry["sha256"]:
                    raise SandboxIntegrityError(f"blob digest mismatch for {fentry['path']}")
        if int(manifest.get("file_count", -1)) != len(manifest["files"]):
            raise SandboxIntegrityError(f"manifest file_count mismatch for {snapshot_id}")
        if int(manifest.get("total_bytes", -1)) != size_sum:
            raise SandboxIntegrityError(f"manifest total_bytes mismatch for {snapshot_id}")
        for drel in manifest["dirs"]:
            _validate_rel_parts(drel)
        return manifest

    def verify_snapshot_integrity(self, snapshot_id: str) -> Dict[str, Any]:
        """Verify manifest checksum and SHA-256 digest of every referenced blob."""
        with self._lock:
            self._check_open()
            manifest = self._load_manifest(snapshot_id, verify_blobs=True)
            return {
                "snapshot_id": snapshot_id,
                "ok": True,
                "file_count": manifest["file_count"],
                "total_bytes": manifest["total_bytes"],
                "vram_mb": 0.0,
            }

    def clone(
        self,
        snapshot_id: str,
        *,
        label: Optional[str] = None,
        parent_id: Optional[str] = None,
        budget: Optional[ResourceBudget] = None,
        cow_mode: str = "hardlink_readonly",
        metadata: Optional[Dict[str, Any]] = None,
        _initial_state: str = "ACTIVE",
    ) -> SandboxHandle:
        """
        Provision a new isolated sandbox from snapshot_id using hardlink CoW
        (or detached copy mode). Sub-60ms target on local NVMe/SSD.
        """
        t0 = time.perf_counter()
        if cow_mode not in VALID_COW_MODES:
            raise ValueError(f"unsupported cow_mode: {cow_mode!r}")
        eff_budget = budget or self.default_budget
        eff_budget.validate()

        with self._lock:
            self._check_open()
            max_conc = min(self.default_budget.max_concurrent_sandboxes, eff_budget.max_concurrent_sandboxes)
            if self._count_live_sandboxes() >= max_conc:
                raise SandboxBudgetError(
                    f"max_concurrent_sandboxes={max_conc} reached"
                )
            manifest = self._load_manifest(snapshot_id, verify_blobs=False)
            if manifest["file_count"] > eff_budget.max_files:
                raise SandboxBudgetError(f"snapshot exceeds max_files={eff_budget.max_files}")
            if manifest["total_bytes"] > eff_budget.max_bytes:
                raise SandboxBudgetError(f"snapshot exceeds max_bytes={eff_budget.max_bytes}")

            sid = f"sbx_{uuid.uuid4().hex[:16]}"
            base, work, tmp = self._sandbox_dirs(sid)
            home = base / "home"
            work.mkdir(parents=True, exist_ok=False)
            tmp.mkdir(parents=True, exist_ok=False)
            home.mkdir(parents=True, exist_ok=False)

            ref_rows: List[Tuple[str, str, str]] = []
            hardlinks = 0
            copies = 0
            try:
                for drel in manifest["dirs"]:
                    dpath, _ = resolve_sandbox_path(work, drel)
                    dpath.mkdir(parents=True, exist_ok=True)
                for fentry in manifest["files"]:
                    fpath, norm_rel = resolve_sandbox_path(work, fentry["path"])
                    mode_used = self._materialize_blob(fentry["sha256"], fpath, cow_mode=cow_mode)
                    if mode_used == "hardlink":
                        hardlinks += 1
                        ref_rows.append((sid, norm_rel, fentry["sha256"]))
                    else:
                        copies += 1

                provision_ms = (time.perf_counter() - t0) * 1000.0
                now = _now_ns()
                self._conn.execute(
                    """
                    INSERT INTO sandboxes(
                        sandbox_id, parent_id, base_snapshot_id, label, state, cow_mode,
                        workspace_path, created_ns, updated_ns, provision_ms, budget_json,
                        cpu_only, vram_mb, meta_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?)
                    """,
                    (
                        sid,
                        parent_id,
                        snapshot_id,
                        label,
                        _initial_state,
                        cow_mode,
                        str(work),
                        now,
                        now,
                        round(provision_ms, 4),
                        _canonical_json(eff_budget.to_dict()),
                        1 if eff_budget.cpu_only else 0,
                        _canonical_json(metadata or {}),
                    ),
                )
                if ref_rows:
                    self._conn.executemany(
                        "INSERT INTO blob_refs(sandbox_id, rel_path, sha256) VALUES (?, ?, ?)",
                        ref_rows,
                    )
                self._record_event(
                    "clone",
                    sandbox_id=sid,
                    snapshot_id=snapshot_id,
                    latency_ms=provision_ms,
                    ok=True,
                    detail={
                        "hardlinks": hardlinks,
                        "copies": copies,
                        "cow_mode": cow_mode,
                        "state": _initial_state,
                    },
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                blob_map = self._build_blob_ino_map(d for _, _, d in ref_rows)
                _safe_rmtree(base, blob_by_ino=blob_map)
                raise
            return SandboxHandle(
                sandbox_id=sid,
                workspace_path=work,
                tmp_path=tmp,
                parent_id=parent_id,
                base_snapshot_id=snapshot_id,
                cow_mode=cow_mode,
                budget=eff_budget,
                provision_ms=provision_ms,
                from_warm_pool=False,
            )

    def fork(
        self,
        sandbox_id: str,
        *,
        label: Optional[str] = None,
        budget: Optional[ResourceBudget] = None,
        cow_mode: str = "hardlink_readonly",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Tuple[SandboxHandle, SnapshotReceipt]:
        """Snapshot sandbox_id and immediately clone an independent child workspace."""
        with self._lock:
            self._check_open()
            snap = self.snapshot(sandbox_id, label=label or f"fork_of_{sandbox_id}")
            child = self.clone(
                snap.snapshot_id,
                label=label,
                parent_id=sandbox_id,
                budget=budget,
                cow_mode=cow_mode,
                metadata=metadata,
            )
            return child, snap

    def rollback(self, sandbox_id: str, snapshot_id: str) -> Dict[str, Any]:
        """
        Atomically roll sandbox_id back to snapshot_id via staging-dir swap.
        Re-verifies manifest checksum and blob presence before swapping.
        """
        t0 = time.perf_counter()
        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            cow_mode = str(row["cow_mode"])
            budget = ResourceBudget(**json.loads(row["budget_json"]))
            manifest = self._load_manifest(snapshot_id, verify_blobs=False)
            if manifest["file_count"] > budget.max_files:
                raise SandboxBudgetError(f"snapshot exceeds max_files={budget.max_files}")
            if manifest["total_bytes"] > budget.max_bytes:
                raise SandboxBudgetError(f"snapshot exceeds max_bytes={budget.max_bytes}")

            base, work, _ = self._sandbox_dirs(sandbox_id)
            staging = base / f".restore_{uuid.uuid4().hex}"
            old_work = base / f".old_work_{uuid.uuid4().hex}"
            staging.mkdir(parents=True, exist_ok=False)

            new_refs: List[Tuple[str, str, str]] = []
            try:
                for drel in manifest["dirs"]:
                    dpath, _ = resolve_sandbox_path(staging, drel)
                    dpath.mkdir(parents=True, exist_ok=True)
                for fentry in manifest["files"]:
                    fpath, norm_rel = resolve_sandbox_path(staging, fentry["path"])
                    mode_used = self._materialize_blob(fentry["sha256"], fpath, cow_mode=cow_mode)
                    if mode_used == "hardlink":
                        new_refs.append((sandbox_id, norm_rel, fentry["sha256"]))
            except Exception:
                blob_map = self._build_blob_ino_map(d for _, _, d in new_refs)
                _safe_rmtree(staging, blob_by_ino=blob_map)
                raise

            # Swap old workspace out, move restored staging in, then safely delete old tree.
            old_blobs = [
                str(r["sha256"])
                for r in self._conn.execute(
                    "SELECT DISTINCT sha256 FROM blob_refs WHERE sandbox_id = ?",
                    (sandbox_id,),
                ).fetchall()
            ]
            os.rename(work, old_work)
            try:
                os.rename(staging, work)
            except Exception:
                if old_work.exists() and not work.exists():
                    os.rename(old_work, work)
                blob_map = self._build_blob_ino_map(d for _, _, d in new_refs)
                _safe_rmtree(staging, blob_by_ino=blob_map)
                raise

            _safe_rmtree(old_work, blob_by_ino=self._build_blob_ino_map(old_blobs))
            self._conn.execute("DELETE FROM blob_refs WHERE sandbox_id = ?", (sandbox_id,))
            if new_refs:
                self._conn.executemany(
                    "INSERT INTO blob_refs(sandbox_id, rel_path, sha256) VALUES (?, ?, ?)",
                    new_refs,
                )
            rollback_ms = (time.perf_counter() - t0) * 1000.0
            self._conn.execute(
                "UPDATE sandboxes SET base_snapshot_id = ?, updated_ns = ? WHERE sandbox_id = ?",
                (snapshot_id, _now_ns(), sandbox_id),
            )
            self._record_event(
                "rollback",
                sandbox_id=sandbox_id,
                snapshot_id=snapshot_id,
                latency_ms=rollback_ms,
                ok=True,
                detail={"files": manifest["file_count"], "bytes": manifest["total_bytes"]},
            )
            self._conn.commit()
            return {
                "sandbox_id": sandbox_id,
                "snapshot_id": snapshot_id,
                "file_count": manifest["file_count"],
                "total_bytes": manifest["total_bytes"],
                "rollback_ms": round(rollback_ms, 4),
                "ok": True,
                "vram_mb": 0.0,
                "docker_used": False,
            }

    def promote_warm(self, sandbox_id: str, *, label: Optional[str] = None) -> SandboxHandle:
        """Promote a WARM pool sandbox to ACTIVE state in SQLite WAL."""
        t0 = time.perf_counter()
        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            if row["state"] != "WARM":
                raise SandboxError(f"sandbox {sandbox_id} is not in WARM state (got {row['state']})")
            self._conn.execute(
                "UPDATE sandboxes SET state = 'ACTIVE', label = COALESCE(?, label), updated_ns = ? WHERE sandbox_id = ?",
                (label, _now_ns(), sandbox_id),
            )
            self._record_event(
                "warm_acquire",
                sandbox_id=sandbox_id,
                snapshot_id=row["base_snapshot_id"],
                latency_ms=0.0,
                ok=True,
            )
            event_id = int(self._conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            self._conn.commit()
            acquire_ms = (time.perf_counter() - t0) * 1000.0
            self._conn.execute(
                "UPDATE events SET latency_ms = ? WHERE event_id = ?",
                (round(acquire_ms, 4), event_id),
            )
            self._conn.commit()
            updated = self._get_sandbox_row(sandbox_id)
            return SandboxHandle(
                sandbox_id=updated["sandbox_id"],
                workspace_path=self._sandbox_dirs(sandbox_id)[1],
                tmp_path=self._sandbox_dirs(sandbox_id)[2],
                parent_id=updated["parent_id"],
                base_snapshot_id=updated["base_snapshot_id"],
                cow_mode=updated["cow_mode"],
                budget=ResourceBudget(**json.loads(updated["budget_json"])),
                provision_ms=acquire_ms,
                from_warm_pool=True,
            )

    def exec(
        self,
        sandbox_id: str,
        argv: Sequence[str],
        *,
        extra_env: Optional[Dict[str, str]] = None,
        timeout_s: Optional[float] = None,
        cwd_rel: Optional[str] = None,
        writable_paths: Optional[Iterable[str]] = None,
        base_env: Optional[Dict[str, str]] = None,
        isolate_hardlinks: bool = True,
    ) -> ExecReceipt:
        """
        Execute argv (shell=False) inside sandbox_id with scrubbed CPU-only env,
        bounded output capture, wall-clock timeout, CREATE_SUSPENDED Win32 Job Object
        attachment (or POSIX rlimits), hardlink CoW isolation, and post-exec
        symlink/reparse and disk-budget auditing across work, tmp, and home.
        """
        if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise ValueError("argv must be a non-empty sequence of non-empty strings")

        with self._lock:
            self._check_open()
            row = self._get_sandbox_row(sandbox_id)
            budget = ResourceBudget(**json.loads(row["budget_json"]))
            base, work, tmp = self._sandbox_dirs(sandbox_id)
            home = base / "home"
            _assert_not_reparse(base)
            _assert_not_reparse(work)
            if os.path.lexists(tmp):
                _assert_not_reparse(tmp)
            if os.path.lexists(home):
                _assert_not_reparse(home)
            if cwd_rel:
                cwd_path, _ = resolve_sandbox_path(work, cwd_rel)
                if not cwd_path.is_dir():
                    raise SandboxNotFoundError(f"cwd_rel is not a directory: {cwd_rel}")
            else:
                cwd_path = work

            # Pre-detach explicitly requested writable paths so raw subprocesses
            # can modify them without mutating shared snapshot blobs.
            if writable_paths:
                for rel in writable_paths:
                    self.ensure_writable(sandbox_id, rel)

            # Detach remaining shared hardlinks into private read-only copies so
            # even same-user chmod+write inside a subprocess cannot corrupt CAS blobs
            # or sibling sandboxes while accidental writes still fail closed.
            if isolate_hardlinks and str(row["cow_mode"]) == "hardlink_readonly":
                self._isolate_hardlinks_for_exec(sandbox_id, work)

            if timeout_s is None:
                eff_timeout = float(budget.max_timeout_s)
            else:
                if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
                    raise SandboxBudgetError(f"timeout_s must be a finite number in (0, {budget.max_timeout_s}]")
                eff_timeout = float(timeout_s)
            if not math.isfinite(eff_timeout) or eff_timeout <= 0.0 or eff_timeout > budget.max_timeout_s:
                raise SandboxBudgetError(
                    f"timeout_s={eff_timeout} must be a finite number in (0, {budget.max_timeout_s}]"
                )

            env, scrubbed_keys = scrub_environment(
                base_env,
                sandbox_tmp=tmp,
                sandbox_home=home,
                extra_env=extra_env,
                cpu_only=budget.cpu_only,
                strip_proxy_env=budget.strip_proxy_env,
            )
            tmp.mkdir(parents=True, exist_ok=True)
            for sub in ("appdata", "localappdata", "cache"):
                (home / sub).mkdir(parents=True, exist_ok=True)

        # Spawn outside manager lock so concurrent sandboxes run in parallel.
        t0 = time.perf_counter()
        job = _Win32JobGuard(
            memory_mb=budget.max_memory_mb,
            active_processes=budget.max_active_processes,
        )
        stdout_sink: Dict[str, Any] = {"data": b"", "total": 0, "truncated": False}
        stderr_sink: Dict[str, Any] = {"data": b"", "total": 0, "truncated": False}
        timed_out = False
        exit_code: Optional[int] = None
        err_msg: Optional[str] = None
        memory_enforced = "none"

        proc: Optional[subprocess.Popen[bytes]] = None
        win_hp: Optional[int] = None
        t_out: Optional[threading.Thread] = None
        t_err: Optional[threading.Thread] = None
        try:
            if IS_WINDOWS:
                win_hp, stdout_stream, stderr_stream, memory_enforced = _spawn_win32_suspended_in_job(
                    argv,
                    cwd=cwd_path,
                    env=env,
                    job=job,
                )
            else:
                preexec_fn = None
                if budget.max_memory_mb > 0:
                    try:
                        import resource as _resource

                        limit_bytes = budget.max_memory_mb * 1024 * 1024

                        def _apply_posix_limits() -> None:
                            _resource.setrlimit(_resource.RLIMIT_AS, (limit_bytes, limit_bytes))

                        preexec_fn = _apply_posix_limits
                        memory_enforced = "posix_rlimit_as"
                    except Exception:
                        memory_enforced = "unavailable"
                proc = subprocess.Popen(
                    list(argv),
                    cwd=str(cwd_path),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    shell=False,
                    preexec_fn=preexec_fn,
                )
                stdout_stream = proc.stdout
                stderr_stream = proc.stderr

            t_out = threading.Thread(
                target=_drain_stream_capped,
                args=(stdout_stream, budget.max_output_bytes, stdout_sink),
                daemon=True,
            )
            t_err = threading.Thread(
                target=_drain_stream_capped,
                args=(stderr_stream, budget.max_output_bytes, stderr_sink),
                daemon=True,
            )
            t_out.start()
            t_err.start()

            if IS_WINDOWS and win_hp is not None:
                wait_ms = max(1, int(math.ceil(eff_timeout * 1000.0)))
                wait_rc = _winapi.WaitForSingleObject(win_hp, wait_ms)
                if wait_rc == _winapi.WAIT_TIMEOUT:
                    timed_out = True
                    err_msg = f"timeout after {eff_timeout:.3f}s"
                    if job.mode == "win32_job_object":
                        job.terminate(137)
                    else:
                        _winapi.TerminateProcess(win_hp, 137)
                    wait_rc2 = _winapi.WaitForSingleObject(win_hp, 3000)
                    if wait_rc2 == _winapi.WAIT_TIMEOUT:
                        _winapi.TerminateProcess(win_hp, 137)
                        exit_code = -9
                    else:
                        exit_code = int(_winapi.GetExitCodeProcess(win_hp))
                else:
                    exit_code = int(_winapi.GetExitCodeProcess(win_hp))
            elif proc is not None:
                try:
                    exit_code = proc.wait(timeout=eff_timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    err_msg = f"timeout after {eff_timeout:.3f}s"
                    proc.kill()
                    try:
                        exit_code = proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        exit_code = -9
        except (OSError, SandboxError) as exc:
            err_msg = f"exec_error: {exc}"
            if memory_enforced == "none" and IS_WINDOWS:
                memory_enforced = job.mode
        finally:
            if t_out is not None:
                t_out.join(timeout=2.0)
            if t_err is not None:
                t_err.join(timeout=2.0)
            if win_hp is not None:
                try:
                    _winapi.CloseHandle(win_hp)
                except OSError:
                    pass
            job.close()

        duration_ms = (time.perf_counter() - t0) * 1000.0
        stdout_text = stdout_sink["data"].decode("utf-8", errors="replace")
        stderr_text = stderr_sink["data"].decode("utf-8", errors="replace")
        output_truncated = bool(stdout_sink["truncated"] or stderr_sink["truncated"])

        with self._lock:
            self._check_open()
            removed_links: List[str] = []
            for label_dir, tree_dir in (("work", work), ("tmp", tmp), ("home", home)):
                for rel in _purge_reparse_points(tree_dir):
                    removed_links.append(f"{label_dir}/{rel}" if rel != "." else label_dir)
            symlink_violation = bool(removed_links)
            if symlink_violation and not err_msg:
                err_msg = f"symlink_escape_detected: {removed_links}"

            blob_violations = (
                self._audit_blob_refs_integrity(sandbox_id, work)
                if (not isolate_hardlinks and str(row["cow_mode"]) == "hardlink_readonly")
                else []
            )
            blob_tamper_violation = bool(blob_violations)
            if blob_tamper_violation and not err_msg:
                err_msg = f"blob_integrity_violation: {blob_violations}"

            file_count_after = 0
            total_bytes_after = 0
            for tree_dir in (work, tmp, home):
                if tree_dir.is_dir():
                    fc, tb = _measure_tree(tree_dir)
                    file_count_after += fc
                    total_bytes_after += tb
            disk_budget_ok = (
                file_count_after <= budget.max_files and total_bytes_after <= budget.max_bytes
            )
            if not disk_budget_ok and not err_msg:
                err_msg = (
                    f"disk_budget_exceeded: files={file_count_after}/{budget.max_files}, "
                    f"bytes={total_bytes_after}/{budget.max_bytes}"
                )

            ok = (
                exit_code == 0
                and not timed_out
                and not symlink_violation
                and not blob_tamper_violation
                and disk_budget_ok
                and err_msg is None
            )
            digest_payload = {
                "sandbox_id": sandbox_id,
                "argv": list(argv),
                "exit_code": exit_code,
                "timed_out": timed_out,
                "duration_ms": round(duration_ms, 4),
                "stdout_bytes": stdout_sink["total"],
                "stderr_bytes": stderr_sink["total"],
                "stdout_sha256": _sha256_bytes(stdout_sink["data"]),
                "stderr_sha256": _sha256_bytes(stderr_sink["data"]),
                "output_truncated": output_truncated,
                "scrubbed_env_count": len(scrubbed_keys),
                "cpu_only": budget.cpu_only,
                "cuda_visible_devices": env.get("CUDA_VISIBLE_DEVICES", ""),
                "memory_limit_mb": budget.max_memory_mb,
                "memory_enforced": memory_enforced,
                "symlink_violation": symlink_violation,
                "blob_tamper_violation": blob_tamper_violation,
                "disk_budget_ok": disk_budget_ok,
                "file_count_after": file_count_after,
                "total_bytes_after": total_bytes_after,
                "error": err_msg,
                "ok": ok,
                "vram_mb": 0.0,
            }
            receipt_sha = _sha256_bytes(_canonical_json(digest_payload).encode("utf-8"))
            cur = self._conn.execute(
                """
                INSERT INTO executions(
                    ts_ns, sandbox_id, argv_json, exit_code, timed_out, duration_ms,
                    stdout_bytes, stderr_bytes, output_truncated, scrubbed_env_count,
                    memory_enforced, symlink_violation, disk_budget_ok, ok, receipt_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now_ns(),
                    sandbox_id,
                    _canonical_json(list(argv)),
                    exit_code,
                    1 if timed_out else 0,
                    round(duration_ms, 4),
                    int(stdout_sink["total"]),
                    int(stderr_sink["total"]),
                    1 if output_truncated else 0,
                    len(scrubbed_keys),
                    memory_enforced,
                    1 if symlink_violation else 0,
                    1 if disk_budget_ok else 0,
                    1 if ok else 0,
                    receipt_sha,
                ),
            )
            exec_id = int(cur.lastrowid)
            self._record_event(
                "exec",
                sandbox_id=sandbox_id,
                latency_ms=duration_ms,
                ok=ok,
                detail={
                    "exec_id": exec_id,
                    "exit_code": exit_code,
                    "timed_out": timed_out,
                    "symlink_violation": symlink_violation,
                    "blob_tamper_violation": blob_tamper_violation,
                    "disk_budget_ok": disk_budget_ok,
                    "memory_enforced": memory_enforced,
                },
            )
            self._conn.commit()

        return ExecReceipt(
            exec_id=exec_id,
            sandbox_id=sandbox_id,
            argv=list(argv),
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=duration_ms,
            stdout=stdout_text,
            stderr=stderr_text,
            stdout_bytes=int(stdout_sink["total"]),
            stderr_bytes=int(stderr_sink["total"]),
            output_truncated=output_truncated,
            scrubbed_env_count=len(scrubbed_keys),
            cpu_only=budget.cpu_only,
            cuda_visible_devices=env.get("CUDA_VISIBLE_DEVICES", ""),
            memory_limit_mb=budget.max_memory_mb,
            memory_enforced=memory_enforced,
            symlink_violation=symlink_violation,
            disk_budget_ok=disk_budget_ok,
            file_count_after=file_count_after,
            total_bytes_after=total_bytes_after,
            ok=ok,
            error=err_msg,
            receipt_sha256=receipt_sha,
            blob_tamper_violation=blob_tamper_violation,
        )

    def destroy(self, sandbox_id: str) -> Dict[str, Any]:
        """Safely destroy a sandbox directory and mark it DESTROYED in SQLite WAL."""
        t0 = time.perf_counter()
        with self._lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT state FROM sandboxes WHERE sandbox_id = ?",
                (sandbox_id,),
            ).fetchone()
            if row is None:
                raise SandboxNotFoundError(f"sandbox not found: {sandbox_id}")
            if row["state"] == "DESTROYED":
                return {"sandbox_id": sandbox_id, "already_destroyed": True, "ok": True}

            blobs = [
                str(r["sha256"])
                for r in self._conn.execute(
                    "SELECT DISTINCT sha256 FROM blob_refs WHERE sandbox_id = ?",
                    (sandbox_id,),
                ).fetchall()
            ]
            base, _, _ = self._sandbox_dirs(sandbox_id)
            _safe_rmtree(base, blob_by_ino=self._build_blob_ino_map(blobs))
            self._conn.execute("DELETE FROM blob_refs WHERE sandbox_id = ?", (sandbox_id,))
            destroy_ms = (time.perf_counter() - t0) * 1000.0
            self._conn.execute(
                "UPDATE sandboxes SET state = 'DESTROYED', updated_ns = ? WHERE sandbox_id = ?",
                (_now_ns(), sandbox_id),
            )
            self._record_event("destroy", sandbox_id=sandbox_id, latency_ms=destroy_ms, ok=True)
            self._conn.commit()
            return {
                "sandbox_id": sandbox_id,
                "already_destroyed": False,
                "destroy_ms": round(destroy_ms, 4),
                "ok": True,
            }

    def purge_all_for_teardown(self) -> None:
        """
        Explicit teardown helper removing read-only flags on CAS blobs and snapshot
        manifests inside self.root_dir so ephemeral test directories delete cleanly on Windows.
        """
        with self._lock:
            if not self._closed:
                self.close()
            _safe_rmtree(self.root_dir)

    def ledger_summary(self) -> Dict[str, Any]:
        """Return SQLite WAL lifecycle telemetry and latency percentiles."""
        with self._lock:
            self._check_open()
            sb_states = {
                str(r["state"]): int(r["cnt"])
                for r in self._conn.execute(
                    "SELECT state, COUNT(*) AS cnt FROM sandboxes GROUP BY state"
                ).fetchall()
            }
            snap_count = self._count_snapshots()
            exec_count = int(self._conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0])
            event_count = int(self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            latencies: Dict[str, Dict[str, float]] = {}
            for op in ("create", "snapshot", "clone", "rollback", "warm_acquire", "exec", "destroy"):
                vals = [
                    float(r["latency_ms"])
                    for r in self._conn.execute(
                        "SELECT latency_ms FROM events WHERE op = ? AND ok = 1 ORDER BY latency_ms ASC",
                        (op,),
                    ).fetchall()
                ]
                if vals:
                    latencies[op] = _percentiles(vals)
            wal_mode = str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])
            return {
                "schema_version": SCHEMA_VERSION,
                "journal_mode": wal_mode,
                "sandboxes_by_state": sb_states,
                "snapshot_count": snap_count,
                "execution_count": exec_count,
                "event_count": event_count,
                "latencies_ms": latencies,
                "vram_mb": 0.0,
                "docker_used": False,
            }


def _percentiles(sorted_vals: Sequence[float]) -> Dict[str, float]:
    if not sorted_vals:
        return {}
    n = len(sorted_vals)

    def _p(q: float) -> float:
        idx = min(n - 1, max(0, int(round((n - 1) * q))))
        return round(float(sorted_vals[idx]), 4)

    return {
        "count": float(n),
        "min": round(float(sorted_vals[0]), 4),
        "p50": _p(0.50),
        "p95": _p(0.95),
        "p99": _p(0.99),
        "max": round(float(sorted_vals[-1]), 4),
    }


class WarmPool:
    """
    Pre-warmed pool of hardlink-CoW sandboxes cloned from a fixed base snapshot
    for sub-millisecond agent workspace acquisition.
    """

    def __init__(
        self,
        manager: SandboxManager,
        base_snapshot_id: str,
        *,
        capacity: int = 4,
        cow_mode: str = "hardlink_readonly",
        budget: Optional[ResourceBudget] = None,
        auto_refill: bool = True,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.manager = manager
        self.base_snapshot_id = base_snapshot_id
        self.capacity = capacity
        self.cow_mode = cow_mode
        self.budget = budget
        self.auto_refill = auto_refill

        self._lock = threading.Lock()
        self._ready: List[str] = []
        self._closed = False
        self._refill_threads: List[threading.Thread] = []

    def prewarm(self) -> int:
        """Synchronously fill the pool up to capacity. Returns count created."""
        created = 0
        while True:
            with self._lock:
                if self._closed or len(self._ready) >= self.capacity:
                    return created
            handle = self.manager.clone(
                self.base_snapshot_id,
                label="warm_pool_slot",
                budget=self.budget,
                cow_mode=self.cow_mode,
                _initial_state="WARM",
            )
            with self._lock:
                if self._closed:
                    try:
                        self.manager.destroy(handle.sandbox_id)
                    except SandboxError:
                        pass
                    return created
                self._ready.append(handle.sandbox_id)
                created += 1

    def _spawn_refill(self) -> None:
        def _worker() -> None:
            try:
                self.prewarm()
            except SandboxError:
                pass

        t = threading.Thread(target=_worker, daemon=True)
        with self._lock:
            self._refill_threads = [th for th in self._refill_threads if th.is_alive()]
            self._refill_threads.append(t)
        t.start()

    def acquire(self, *, label: Optional[str] = None) -> SandboxHandle:
        """Pop a pre-warmed sandbox immediately, or fall back to direct clone if empty."""
        sid: Optional[str] = None
        with self._lock:
            if self._closed:
                raise SandboxError("WarmPool is closed")
            if self._ready:
                sid = self._ready.pop(0)
        if sid is not None:
            handle = self.manager.promote_warm(sid, label=label)
            if self.auto_refill:
                self._spawn_refill()
            return handle
        handle = self.manager.clone(
            self.base_snapshot_id,
            label=label,
            budget=self.budget,
            cow_mode=self.cow_mode,
        )
        if self.auto_refill:
            self._spawn_refill()
        return handle

    def ready_count(self) -> int:
        with self._lock:
            return len(self._ready)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            threads = list(self._refill_threads)
        for th in threads:
            th.join(timeout=5.0)
        with self._lock:
            leftover = list(self._ready)
            self._ready.clear()
        for sid in leftover:
            try:
                self.manager.destroy(sid)
            except SandboxError:
                pass

    def __enter__(self) -> "WarmPool":
        self.prewarm()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def run_benchmark(
    root_dir: Path,
    *,
    file_count: int = 25,
    file_bytes: int = 4096,
    iterations: int = 40,
    pool_size: int = 8,
) -> Dict[str, Any]:
    """Run real filesystem latency benchmark for snapshot, clone, fork, rollback, and warm acquire."""
    bench_root = root_dir / f"bench_{uuid.uuid4().hex[:10]}"
    budget = ResourceBudget(max_concurrent_sandboxes=max(64, iterations + pool_size + 16), max_snapshots=max(128, iterations * 2 + 16))
    mgr = SandboxManager(bench_root, default_budget=budget)
    try:
        files = {
            f"src/mod_{i:02d}.py": (f"# module {i}\nVALUE = {i}\n" + ("x" * file_bytes))[:file_bytes]
            for i in range(file_count)
        }
        seed = mgr.create_sandbox(files=files, label="bench_seed")
        snap_base = mgr.snapshot(seed.sandbox_id, label="bench_base")

        clone_ms: List[float] = []
        snapshot_ms: List[float] = []
        fork_ms: List[float] = []
        rollback_ms: List[float] = []
        warm_ms: List[float] = []

        clones: List[str] = []
        for i in range(iterations):
            tc0 = time.perf_counter()
            h = mgr.clone(snap_base.snapshot_id, label=f"clone_{i}")
            clone_ms.append((time.perf_counter() - tc0) * 1000.0)
            clones.append(h.sandbox_id)

        # Verify hardlink deduplication: check inode equality between clone 0 and CAS blob.
        sample_rel = "src/mod_00.py"
        sample_clone = mgr._sandbox_dirs(clones[0])[1] / sample_rel
        ref_sha = mgr._conn.execute(
            "SELECT sha256 FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
            (clones[0], sample_rel),
        ).fetchone()["sha256"]
        sample_blob = mgr._blob_path(str(ref_sha))
        hardlink_verified = os.lstat(sample_clone).st_ino == os.lstat(sample_blob).st_ino

        for i in range(min(20, iterations)):
            sid = clones[i]
            mgr.write_file(sid, "src/delta.txt", f"delta-{i}")
            ts0 = time.perf_counter()
            mgr.snapshot(sid, label=f"snap_{i}")
            snapshot_ms.append((time.perf_counter() - ts0) * 1000.0)
            tr0 = time.perf_counter()
            mgr.rollback(sid, snap_base.snapshot_id)
            rollback_ms.append((time.perf_counter() - tr0) * 1000.0)

        for i in range(min(20, iterations)):
            t0 = time.perf_counter()
            child, _ = mgr.fork(clones[i], label=f"fork_{i}")
            fork_ms.append((time.perf_counter() - t0) * 1000.0)
            mgr.destroy(child.sandbox_id)

        pool = WarmPool(mgr, snap_base.snapshot_id, capacity=pool_size, auto_refill=False)
        pool.prewarm()
        for i in range(pool_size):
            tw0 = time.perf_counter()
            wh = pool.acquire(label=f"warm_{i}")
            warm_ms.append((time.perf_counter() - tw0) * 1000.0)
            mgr.destroy(wh.sandbox_id)
        pool.close()

        for sid in clones:
            mgr.destroy(sid)
        mgr.destroy(seed.sandbox_id)

        summary = {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "file_count": file_count,
            "file_bytes": file_bytes,
            "total_workspace_bytes": file_count * file_bytes,
            "iterations": iterations,
            "pool_size": pool_size,
            "hardlink_inode_shared": hardlink_verified,
            "clone_cold_ms": _percentiles(sorted(clone_ms)),
            "warm_acquire_ms": _percentiles(sorted(warm_ms)),
            "snapshot_ms": _percentiles(sorted(snapshot_ms)),
            "rollback_ms": _percentiles(sorted(rollback_ms)),
            "fork_ms": _percentiles(sorted(fork_ms)),
            "sub_60ms_clone_p95": _percentiles(sorted(clone_ms))["p95"] < 60.0,
            "sub_60ms_warm_p95": _percentiles(sorted(warm_ms))["p95"] < 60.0,
            "ledger_summary": mgr.ledger_summary(),
            "vram_mb": 0.0,
            "docker_used": False,
        }
        return summary
    finally:
        mgr.purge_all_for_teardown()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean-room ephemeral composable workspace sandbox benchmark CLI."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_bench = sub.add_parser("bench", help="Benchmark hardlink CoW clone, fork, snapshot, rollback, and warm acquire.")
    p_bench.add_argument("--root", type=Path, default=None)
    p_bench.add_argument("--files", type=int, default=25)
    p_bench.add_argument("--file-bytes", type=int, default=4096)
    p_bench.add_argument("--iterations", type=int, default=40)
    p_bench.add_argument("--pool-size", type=int, default=8)

    args = parser.parse_args(argv)
    if args.cmd == "bench":
        if args.root is None:
            with tempfile.TemporaryDirectory(prefix="composable_sbx_bench_") as td:
                res = run_benchmark(
                    Path(td),
                    file_count=args.files,
                    file_bytes=args.file_bytes,
                    iterations=args.iterations,
                    pool_size=args.pool_size,
                )
        else:
            res = run_benchmark(
                args.root,
                file_count=args.files,
                file_bytes=args.file_bytes,
                iterations=args.iterations,
                pool_size=args.pool_size,
            )
        print(json.dumps(res, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
