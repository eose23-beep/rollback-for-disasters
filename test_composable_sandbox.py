"""Tests for the clean-room ephemeral composable workspace sandbox."""

from __future__ import annotations

import concurrent.futures
import ctypes
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import time
import pytest

from composable_sandbox import (
    IS_WINDOWS,
    ResourceBudget,
    SandboxBudgetError,
    SandboxError,
    SandboxIntegrityError,
    SandboxManager,
    SandboxNotFoundError,
    SandboxSecurityError,
    WarmPool,
    _JOBOBJECT_EXTENDED_LIMIT_INFORMATION_STRUCT,
    resolve_sandbox_path,
    run_benchmark,
    scrub_environment,
)


@pytest.fixture()
def manager(tmp_path: Path):
    mgr = SandboxManager(tmp_path / "sbx_root")
    yield mgr
    mgr.purge_all_for_teardown()


def _create_dir_junction_or_symlink(link_path: Path, target_dir: Path) -> None:
    if IS_WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(target_dir), str(link_path))
    else:
        os.symlink(target_dir, link_path)


def test_snapshot_clone_hardlink_cow_isolation(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(
        files={
            "app.py": "print('v1')\n",
            "sub/data.txt": "alpha",
            "empty_marker/keep.bin": b"\x00\x01\x02",
        },
        label="seed",
    )
    (seed.workspace_path / "empty_dir").mkdir()
    snap = manager.snapshot(seed.sandbox_id, label="base")
    assert snap.file_count == 3
    assert snap.unique_blobs == 3
    assert snap.vram_mb == 0.0
    assert snap.docker_used is False

    c1 = manager.clone(snap.snapshot_id, label="c1")
    c2 = manager.clone(snap.snapshot_id, label="c2")
    assert c1.provision_ms < 60.0
    assert c2.provision_ms < 60.0
    assert (c1.workspace_path / "empty_dir").is_dir()

    # Hardlink shares MFT inode with CAS blob and sibling clone.
    ino_c1 = os.lstat(c1.workspace_path / "app.py").st_ino
    ino_c2 = os.lstat(c2.workspace_path / "app.py").st_ino
    assert ino_c1 == ino_c2

    # write_file atomically breaks hardlink without mutating snapshot or sibling.
    wr = manager.write_file(c1.sandbox_id, "app.py", "print('v2')\n")
    assert wr["cow_detached"] is True
    assert manager.read_file(c1.sandbox_id, "app.py") == b"print('v2')\n"
    assert manager.read_file(c2.sandbox_id, "app.py") == b"print('v1')\n"
    assert manager.verify_snapshot_integrity(snap.snapshot_id)["ok"] is True

    # Deleting inherited file in c1 keeps c2 and CAS blob intact and sealed read-only.
    assert manager.delete_file(c1.sandbox_id, "sub/data.txt") is True
    assert manager.delete_file(c1.sandbox_id, "sub/data.txt") is False
    assert manager.read_file(c2.sandbox_id, "sub/data.txt") == b"alpha"
    c2_data_st = os.lstat(c2.workspace_path / "sub/data.txt")
    assert not (c2_data_st.st_mode & stat.S_IWRITE)


def test_subprocess_cannot_corrupt_snapshot_without_detach(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"shared.txt": "immutable"})
    snap = manager.snapshot(seed.sandbox_id)
    c1 = manager.clone(snap.snapshot_id)
    c2 = manager.clone(snap.snapshot_id)

    # Raw in-place write to read-only hardlink fails cleanly instead of corrupting snapshot.
    res_block = manager.exec(
        c1.sandbox_id,
        [sys.executable, "-c", "open('shared.txt','w').write('corrupted')"],
    )
    assert res_block.exit_code != 0
    assert res_block.ok is False
    assert manager.read_file(c1.sandbox_id, "shared.txt") == b"immutable"
    assert manager.read_file(c2.sandbox_id, "shared.txt") == b"immutable"
    assert manager.verify_snapshot_integrity(snap.snapshot_id)["ok"] is True

    # Explicit writable_paths detaches CoW only for c1.
    res_ok = manager.exec(
        c1.sandbox_id,
        [sys.executable, "-c", "open('shared.txt','w').write('isolated_edit')"],
        writable_paths=["shared.txt"],
    )
    assert res_ok.ok is True
    assert manager.read_file(c1.sandbox_id, "shared.txt") == b"isolated_edit"
    assert manager.read_file(c2.sandbox_id, "shared.txt") == b"immutable"
    assert manager.verify_snapshot_integrity(snap.snapshot_id)["ok"] is True


def test_copy_mode_uses_distinct_inodes(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"a.txt": "hello"})
    snap = manager.snapshot(seed.sandbox_id)
    c1 = manager.clone(snap.snapshot_id, cow_mode="copy")
    c2 = manager.clone(snap.snapshot_id, cow_mode="copy")
    assert os.lstat(c1.workspace_path / "a.txt").st_ino != os.lstat(c2.workspace_path / "a.txt").st_ino
    res = manager.exec(c1.sandbox_id, [sys.executable, "-c", "open('a.txt','w').write('changed')"])
    assert res.ok is True
    assert manager.read_file(c2.sandbox_id, "a.txt") == b"hello"


def test_fork_and_atomic_rollback(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"k.txt": "v1", "nested/x.txt": "orig"})
    (seed.workspace_path / "kept_empty").mkdir()
    snap1 = manager.snapshot(seed.sandbox_id, label="s1")

    child, fork_snap = manager.fork(seed.sandbox_id, label="fork1")
    assert child.parent_id == seed.sandbox_id
    assert child.base_snapshot_id == fork_snap.snapshot_id

    manager.write_file(child.sandbox_id, "k.txt", "v2")
    manager.write_file(child.sandbox_id, "extra.txt", "temp")
    manager.delete_file(child.sandbox_id, "nested/x.txt")
    (child.workspace_path / "kept_empty").rmdir()

    rb = manager.rollback(child.sandbox_id, snap1.snapshot_id)
    assert rb["ok"] is True
    assert manager.read_file(child.sandbox_id, "k.txt") == b"v1"
    assert manager.read_file(child.sandbox_id, "nested/x.txt") == b"orig"
    assert "extra.txt" not in manager.list_files(child.sandbox_id)
    assert (child.workspace_path / "kept_empty").is_dir()

    # No stray staging directories left behind.
    base_dir = manager.sandboxes_dir / child.sandbox_id
    leftovers = [p.name for p in base_dir.iterdir() if p.name.startswith((".restore_", ".old_work_"))]
    assert leftovers == []


def test_destroy_preserves_blob_seal_for_sibling(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"p.txt": "payload"})
    snap = manager.snapshot(seed.sandbox_id)
    c1 = manager.clone(snap.snapshot_id)
    c2 = manager.clone(snap.snapshot_id)
    manager.destroy(c1.sandbox_id)
    assert not (manager.sandboxes_dir / c1.sandbox_id).exists()
    assert manager.read_file(c2.sandbox_id, "p.txt") == b"payload"
    st = os.lstat(c2.workspace_path / "p.txt")
    assert not (st.st_mode & stat.S_IWRITE)
    with pytest.raises(SandboxNotFoundError):
        manager.read_file(c1.sandbox_id, "p.txt")


def test_warm_pool_acquire_refill_and_close(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={f"f{i}.py": f"X={i}\n" for i in range(10)})
    snap = manager.snapshot(seed.sandbox_id)

    pool = WarmPool(manager, snap.snapshot_id, capacity=3, auto_refill=True)
    assert pool.prewarm() == 3
    assert pool.ready_count() == 3

    h1 = pool.acquire(label="job1")
    assert h1.from_warm_pool is True
    assert h1.provision_ms < 60.0
    assert manager.read_file(h1.sandbox_id, "f0.py") == b"X=0\n"

    # Wait briefly for async refill to restore ready count.
    deadline = time.monotonic() + 3.0
    while pool.ready_count() < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pool.ready_count() == 3

    # Drain without refill to verify fallback clone path.
    pool.auto_refill = False
    handles = [pool.acquire(label=f"drain_{i}") for i in range(4)]
    assert sum(1 for h in handles if h.from_warm_pool) == 3
    assert handles[-1].from_warm_pool is False

    for h in [h1, *handles]:
        manager.destroy(h.sandbox_id)
    pool.close()
    summary = manager.ledger_summary()
    assert summary["sandboxes_by_state"].get("WARM", 0) == 0


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        ".",
        "./",
        "../outside.txt",
        "a/../../outside.txt",
        "..\\outside.txt",
        "/abs/path.txt",
        "\\abs\\path.txt",
        "//server/share/file.txt",
        "C:\\Windows\\win.ini",
        "C:/Windows/win.ini",
        "foo.txt:hidden_stream",
        "CON",
        "nul.txt",
        "COM1",
        "dir/LPT9.py",
        "bad.",
        "bad ",
        "dir/bad ",
        "a\x00b.txt",
        "a/b/",
        "a/b/.",
        "a\nb.txt",
        "a\rb.txt",
        "foo*bar.txt",
        "foo?bar.txt",
        "foo<bar>.txt",
        'foo"bar.txt',
        "foo|bar.txt",
    ],
)
def test_path_traversal_and_win32_guards(manager: SandboxManager, bad_path: str) -> None:
    sb = manager.create_sandbox()
    with pytest.raises(SandboxSecurityError):
        resolve_sandbox_path(sb.workspace_path, bad_path)
    with pytest.raises(SandboxSecurityError):
        manager.write_file(sb.sandbox_id, bad_path, b"x")


def test_junction_escape_blocked_and_purged_safely(manager: SandboxManager, tmp_path: Path) -> None:
    external_dir = tmp_path / "host_secret_dir"
    external_dir.mkdir()
    secret_file = external_dir / "host.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    sb = manager.create_sandbox(files={"ok.txt": "safe"})
    link_path = sb.workspace_path / "escape_link"
    _create_dir_junction_or_symlink(link_path, external_dir)

    with pytest.raises(SandboxSecurityError):
        manager.read_file(sb.sandbox_id, "escape_link/host.txt")
    with pytest.raises(SandboxSecurityError):
        manager.write_file(sb.sandbox_id, "escape_link/pwn.txt", "nope")
    with pytest.raises(SandboxSecurityError):
        manager.snapshot(sb.sandbox_id)
    with pytest.raises(SandboxSecurityError):
        manager.list_files(sb.sandbox_id)

    # exec detects and removes reparse points without touching target files.
    res = manager.exec(sb.sandbox_id, [sys.executable, "-c", "print('ran')"])
    assert res.symlink_violation is True
    assert res.ok is False
    assert not os.path.lexists(link_path)
    assert secret_file.read_text(encoding="utf-8") == "TOP_SECRET"

    # Destroying a sandbox containing a junction must never touch external target.
    _create_dir_junction_or_symlink(link_path, external_dir)
    manager.destroy(sb.sandbox_id)
    assert secret_file.read_text(encoding="utf-8") == "TOP_SECRET"


def test_env_scrub_cpu_only_and_secret_rejection(manager: SandboxManager) -> None:
    sb = manager.create_sandbox()
    fake_token = "sk-" + ("A" * 24)
    dirty_base = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "OPENAI_API_KEY": fake_token,
        "GEMINI_API_KEY": "AIza" + ("B" * 30),
        "AWS_SECRET_ACCESS_KEY": "should_strip",
        "GITHUB_TOKEN": "ghp_" + ("C" * 24),
        "RANDOM_VAR_WITH_TOKEN_VAL": fake_token,
        "HTTP_PROXY": "http://127.0.0.1:9999",
        "CUDA_VISIBLE_DEVICES": "0,1",
        "UNRELATED_HOST_VAR": "should_drop",
    }
    clean, scrubbed = scrub_environment(
        dirty_base,
        sandbox_tmp=sb.tmp_path,
        sandbox_home=manager.sandboxes_dir / sb.sandbox_id / "home",
        extra_env={"SAFE_CUSTOM": "ok_42", "CUDA_VISIBLE_DEVICES": "0"},
        cpu_only=True,
        strip_proxy_env=True,
    )
    assert clean["CUDA_VISIBLE_DEVICES"] == ""
    assert clean["GGML_CUDA_DISABLE"] == "1"
    assert clean["SAFE_CUSTOM"] == "ok_42"
    for leaked in (
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "GITHUB_TOKEN",
        "RANDOM_VAR_WITH_TOKEN_VAL",
        "HTTP_PROXY",
        "UNRELATED_HOST_VAR",
    ):
        assert leaked not in clean
        assert leaked in scrubbed

    with pytest.raises(SandboxSecurityError):
        scrub_environment(
            dirty_base,
            sandbox_tmp=sb.tmp_path,
            sandbox_home=manager.sandboxes_dir / sb.sandbox_id / "home",
            extra_env={"MY_API_KEY": "forbidden"},
        )
    with pytest.raises(SandboxSecurityError):
        scrub_environment(
            dirty_base,
            sandbox_tmp=sb.tmp_path,
            sandbox_home=manager.sandboxes_dir / sb.sandbox_id / "home",
            extra_env={"HARMLESS": fake_token},
        )

    probe_code = (
        "import json, os; print(json.dumps({"
        "'cuda': os.environ.get('CUDA_VISIBLE_DEVICES'),"
        "'ggml': os.environ.get('GGML_CUDA_DISABLE'),"
        "'openai': 'OPENAI_API_KEY' in os.environ,"
        "'proxy': 'HTTP_PROXY' in os.environ,"
        "'safe': os.environ.get('SAFE_CUSTOM'),"
        "'temp': os.environ.get('TEMP'),"
        "'home': os.environ.get('HOME')"
        "}))"
    )
    rc = manager.exec(
        sb.sandbox_id,
        [sys.executable, "-c", probe_code],
        extra_env={"SAFE_CUSTOM": "ok_42"},
        base_env=dirty_base,
    )
    assert rc.ok is True
    assert rc.vram_mb == 0.0
    assert rc.docker_used is False
    data = json.loads(rc.stdout)
    assert data["cuda"] == ""
    assert data["ggml"] == "1"
    assert data["openai"] is False
    assert data["proxy"] is False
    assert data["safe"] == "ok_42"
    assert os.path.normcase(data["temp"]) == os.path.normcase(str(sb.tmp_path))


def test_resource_budgets_timeout_output_cap_and_job_object(manager: SandboxManager) -> None:
    if IS_WINDOWS and ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(_JOBOBJECT_EXTENDED_LIMIT_INFORMATION_STRUCT) == 144

    tight = ResourceBudget(
        max_files=3,
        max_bytes=1024,
        max_file_bytes=512,
        max_timeout_s=1.0,
        max_output_bytes=256,
        max_memory_mb=256,
        max_concurrent_sandboxes=4,
        max_snapshots=3,
    )
    sb = manager.create_sandbox(budget=tight)
    with pytest.raises(SandboxBudgetError):
        manager.write_file(sb.sandbox_id, "too_big.bin", b"x" * 513)

    # Timeout kill.
    rc_to = manager.exec(
        sb.sandbox_id,
        [sys.executable, "-c", "import time; time.sleep(10)"],
        timeout_s=0.35,
    )
    assert rc_to.timed_out is True
    assert rc_to.ok is False
    assert rc_to.duration_ms < 5000.0
    if IS_WINDOWS:
        assert rc_to.memory_enforced == "win32_job_object"

    # Output truncation without pipe deadlock.
    rc_out = manager.exec(
        sb.sandbox_id,
        [sys.executable, "-c", "print('A' * 50000)"],
    )
    assert rc_out.ok is True
    assert rc_out.output_truncated is True
    assert rc_out.stdout_bytes >= 50000
    assert len(rc_out.stdout.encode("utf-8")) <= 256

    # Disk budget breach via subprocess write.
    rc_disk = manager.exec(
        sb.sandbox_id,
        [sys.executable, "-c", "open('boom.bin','wb').write(b'Z' * 2048)"],
    )
    assert rc_disk.disk_budget_ok is False
    assert rc_disk.ok is False

    # Bad argv validation.
    with pytest.raises(ValueError):
        manager.exec(sb.sandbox_id, [])
    with pytest.raises(ValueError):
        manager.exec(sb.sandbox_id, "echo hi")  # type: ignore[arg-type]

    # Max concurrent sandboxes guard.
    sb_list = [manager.create_sandbox(budget=tight) for _ in range(3)]
    with pytest.raises(SandboxBudgetError):
        manager.create_sandbox(budget=tight)
    for item in sb_list:
        manager.destroy(item.sandbox_id)


def test_ledger_wal_and_tamper_detection(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"m.txt": "authentic"})
    snap = manager.snapshot(seed.sandbox_id)
    summary = manager.ledger_summary()
    assert summary["journal_mode"].lower() == "wal"
    assert summary["snapshot_count"] == 1
    assert summary["vram_mb"] == 0.0

    # Tamper with manifest JSON and confirm checksum mismatch raises.
    mpath = Path(snap.manifest_path)
    os.chmod(mpath, stat.S_IREAD | stat.S_IWRITE)
    obj = json.loads(mpath.read_text(encoding="utf-8"))
    obj["manifest"]["label"] = "tampered"
    mpath.write_text(json.dumps(obj), encoding="utf-8")

    with pytest.raises(SandboxIntegrityError):
        manager.verify_snapshot_integrity(snap.snapshot_id)
    with pytest.raises(SandboxIntegrityError):
        manager.clone(snap.snapshot_id)

    # Also confirm tampered CAS blob digest raises SandboxIntegrityError.
    snap2 = manager.snapshot(seed.sandbox_id, label="blob_check")
    m2 = json.loads(Path(snap2.manifest_path).read_text(encoding="utf-8"))
    digest = m2["manifest"]["files"][0]["sha256"]
    bpath = manager._blob_path(digest)
    os.chmod(bpath, stat.S_IREAD | stat.S_IWRITE)
    bpath.write_bytes(b"corrupted_bytes")
    os.chmod(bpath, stat.S_IREAD)
    with pytest.raises(SandboxIntegrityError):
        manager.verify_snapshot_integrity(snap2.snapshot_id)


def test_exec_cwd_timeout_and_win32_memory_cap(manager: SandboxManager) -> None:
    tight = ResourceBudget(max_timeout_s=2.0, max_memory_mb=128)
    sb = manager.create_sandbox(files={"x.txt": "1"}, budget=tight)

    with pytest.raises(SandboxSecurityError):
        manager.exec(sb.sandbox_id, [sys.executable, "-c", "pass"], cwd_rel="../outside")
    with pytest.raises(SandboxBudgetError):
        manager.exec(sb.sandbox_id, [sys.executable, "-c", "pass"], timeout_s=5.0)

    if IS_WINDOWS:
        rc_mem = manager.exec(
            sb.sandbox_id,
            [sys.executable, "-c", "a = bytearray(300 * 1024 * 1024); print(len(a))"],
        )
        assert rc_mem.memory_enforced == "win32_job_object"
        assert rc_mem.ok is False
        assert rc_mem.exit_code != 0


def test_ensure_writable_idempotent(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"w.txt": "v0"})
    snap = manager.snapshot(seed.sandbox_id)
    cl = manager.clone(snap.snapshot_id)
    assert manager.ensure_writable(cl.sandbox_id, "w.txt") is True
    assert manager.ensure_writable(cl.sandbox_id, "w.txt") is False


def test_concurrent_multithread_lifecycle(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={f"f_{i}.txt": f"data-{i}" for i in range(6)})
    snap = manager.snapshot(seed.sandbox_id)

    def _worker(idx: int) -> bool:
        h = manager.clone(snap.snapshot_id, label=f"w_{idx}")
        manager.write_file(h.sandbox_id, "out.txt", f"worker-{idx}")
        rc = manager.exec(
            h.sandbox_id,
            [sys.executable, "-c", "print(open('out.txt').read())"],
        )
        assert rc.ok is True
        assert rc.stdout.strip() == f"worker-{idx}"
        manager.rollback(h.sandbox_id, snap.snapshot_id)
        assert "out.txt" not in manager.list_files(h.sandbox_id)
        manager.destroy(h.sandbox_id)
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_worker, range(16)))
    assert all(results)
    assert manager.verify_snapshot_integrity(snap.snapshot_id)["ok"] is True


def test_benchmark_sub_60ms(tmp_path: Path) -> None:
    res = run_benchmark(tmp_path / "broot", file_count=20, file_bytes=2048, iterations=20, pool_size=4)
    assert res["hardlink_inode_shared"] is True
    assert res["vram_mb"] == 0.0
    assert res["docker_used"] is False
    assert res["sub_60ms_warm_p95"] is True
    assert res["sub_60ms_clone_p95"] is True


def test_cleanroom_text_hygiene() -> None:
    here = Path(__file__).resolve().parent
    for name in ("composable_sandbox.py", "test_composable_sandbox.py"):
        p = here / name
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {name}"
        text = raw.decode("utf-8")
        assert "\u2014" not in text and "\u2013" not in text, f"Non-ASCII dash in {name}"


def test_ntfs_case_insensitive_cow_preserves_blob_seal(manager: SandboxManager) -> None:
    if not IS_WINDOWS:
        pytest.skip("NTFS case-insensitivity test is Windows-only")
    seed = manager.create_sandbox(files={"App.py": "ORIGINAL"})
    snap = manager.snapshot(seed.sandbox_id)
    c1 = manager.clone(snap.snapshot_id)
    c2 = manager.clone(snap.snapshot_id)

    blob_sha = manager._conn.execute(
        "SELECT sha256 FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
        (c1.sandbox_id, "App.py"),
    ).fetchone()["sha256"]
    blob_path = manager._blob_path(str(blob_sha))
    assert not (os.lstat(blob_path).st_mode & stat.S_IWRITE)

    wr = manager.write_file(c1.sandbox_id, "app.py", "CHANGED")
    assert wr["cow_detached"] is True
    assert not (os.lstat(blob_path).st_mode & stat.S_IWRITE)
    assert not (os.lstat(c2.workspace_path / "App.py").st_mode & stat.S_IWRITE)
    remaining = manager._conn.execute(
        "SELECT rel_path FROM blob_refs WHERE sandbox_id = ?", (c1.sandbox_id,)
    ).fetchall()
    assert remaining == []

    # Same protection for delete_file and ensure_writable with mismatched casing.
    c3 = manager.clone(snap.snapshot_id)
    assert manager.ensure_writable(c3.sandbox_id, "app.py") is True
    assert not (os.lstat(blob_path).st_mode & stat.S_IWRITE)
    c4 = manager.clone(snap.snapshot_id)
    assert manager.delete_file(c4.sandbox_id, "app.py") is True
    assert not (os.lstat(blob_path).st_mode & stat.S_IWRITE)
    assert manager.read_file(c2.sandbox_id, "App.py") == b"ORIGINAL"
    assert manager.verify_snapshot_integrity(snap.snapshot_id)["ok"] is True


def test_subprocess_chmod_write_cannot_corrupt_sibling_or_snapshot(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"secret.txt": "CLEAN"})
    snap = manager.snapshot(seed.sandbox_id)
    a1 = manager.clone(snap.snapshot_id)
    a2 = manager.clone(snap.snapshot_id)

    # Default isolate_hardlinks=True detaches into private read-only copy before exec.
    rc = manager.exec(
        a1.sandbox_id,
        [
            sys.executable,
            "-c",
            "import os,stat; os.chmod('secret.txt', stat.S_IREAD|stat.S_IWRITE); open('secret.txt','w').write('LOCAL_ONLY')",
        ],
    )
    assert rc.ok is True
    assert manager.read_file(a1.sandbox_id, "secret.txt") == b"LOCAL_ONLY"
    assert manager.read_file(a2.sandbox_id, "secret.txt") == b"CLEAN"
    assert manager.verify_snapshot_integrity(snap.snapshot_id)["ok"] is True

    # Opting out of isolate_hardlinks still detects post-exec blob tampering.
    b1 = manager.clone(snap.snapshot_id)
    rc_tamper = manager.exec(
        b1.sandbox_id,
        [
            sys.executable,
            "-c",
            "import os,stat; os.chmod('secret.txt', stat.S_IREAD|stat.S_IWRITE); open('secret.txt','w').write('TAMPERED_LONGER')",
        ],
        isolate_hardlinks=False,
    )
    assert rc_tamper.blob_tamper_violation is True
    assert rc_tamper.ok is False
    assert "blob_integrity_violation" in (rc_tamper.error or "")


def test_exec_audits_temp_and_home_budgets_and_reparse_points(manager: SandboxManager, tmp_path: Path) -> None:
    ext = tmp_path / "ext_target"
    ext.mkdir()
    keep = ext / "keep.txt"
    keep.write_text("KEEP", encoding="utf-8")

    tight = ResourceBudget(max_bytes=1024, max_file_bytes=512, max_files=5)
    sb = manager.create_sandbox(budget=tight)

    if IS_WINDOWS:
        code = (
            "import os, _winapi; "
            "open(os.path.join(os.environ['TEMP'], 'huge.bin'), 'wb').write(b'B'*2048); "
            f"_winapi.CreateJunction({str(ext)!r}, os.path.join(os.environ['HOME'], 'junc'))"
        )
    else:
        code = (
            "import os; "
            "open(os.path.join(os.environ['TEMP'], 'huge.bin'), 'wb').write(b'B'*2048); "
            f"os.symlink({str(ext)!r}, os.path.join(os.environ['HOME'], 'junc'))"
        )
    rc = manager.exec(sb.sandbox_id, [sys.executable, "-c", code])
    assert rc.symlink_violation is True
    assert rc.disk_budget_ok is False
    assert rc.ok is False
    assert not os.path.lexists(manager.sandboxes_dir / sb.sandbox_id / "home" / "junc")
    assert keep.read_text(encoding="utf-8") == "KEEP"


def test_nonfinite_timeouts_bool_budget_and_case_collision_rejected(tmp_path: Path) -> None:
    for bad_to in (float("nan"), float("inf"), float("-inf"), 0.0, -1.0):
        with pytest.raises(ValueError):
            ResourceBudget(max_timeout_s=bad_to).validate()
    with pytest.raises(ValueError):
        ResourceBudget(max_files=True).validate()  # type: ignore[arg-type]

    mgr = SandboxManager(
        tmp_path / "strict_mgr",
        default_budget=ResourceBudget(max_concurrent_sandboxes=1, max_snapshots=1),
    )
    try:
        sb = mgr.create_sandbox()
        for bad_to in (float("nan"), float("inf"), float("-inf"), True):
            with pytest.raises(SandboxBudgetError):
                mgr.exec(sb.sandbox_id, [sys.executable, "-c", "pass"], timeout_s=bad_to)  # type: ignore[arg-type]

        # Global manager caps cannot be bypassed with looser per-sandbox budgets.
        with pytest.raises(SandboxBudgetError):
            mgr.create_sandbox(budget=ResourceBudget(max_concurrent_sandboxes=99, max_snapshots=99))
        mgr.snapshot(sb.sandbox_id)
        with pytest.raises(SandboxBudgetError):
            mgr.snapshot(sb.sandbox_id)

        if IS_WINDOWS:
            mgr.destroy(sb.sandbox_id)
            with pytest.raises(SandboxSecurityError):
                mgr.create_sandbox(files={"dup.txt": "first", "DUP.txt": "second"})
    finally:
        mgr.purge_all_for_teardown()


def test_failed_clone_and_rollback_reseal_cas_blobs(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"bad.txt": "BAD", "good.txt": "GOOD"})
    snap = manager.snapshot(seed.sandbox_id)
    sib = manager.clone(snap.snapshot_id)
    rows = manager._conn.execute(
        "SELECT rel_path, sha256 FROM blob_refs WHERE sandbox_id = ?", (sib.sandbox_id,)
    ).fetchall()
    by_rel = {str(r["rel_path"]): str(r["sha256"]) for r in rows}
    first_blob = manager._blob_path(by_rel["bad.txt"])

    orig_mat = manager._materialize_blob
    calls = [0]

    def flaky(digest: str, dst: Path, *, cow_mode: str) -> str:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("simulated failure on 2nd blob")
        return orig_mat(digest, dst, cow_mode=cow_mode)

    manager._materialize_blob = flaky  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError):
            manager.rollback(sib.sandbox_id, snap.snapshot_id)
        assert not (os.lstat(first_blob).st_mode & stat.S_IWRITE)

        calls[0] = 0
        with pytest.raises(OSError):
            manager.clone(snap.snapshot_id)
        assert not (os.lstat(first_blob).st_mode & stat.S_IWRITE)
    finally:
        manager._materialize_blob = orig_mat  # type: ignore[method-assign]


def test_env_scrub_blocks_socks_compound_secrets_and_dir_overrides(manager: SandboxManager, tmp_path: Path) -> None:
    sb = manager.create_sandbox()
    home = manager.sandboxes_dir / sb.sandbox_id / "home"
    clean, scrubbed = scrub_environment(
        {"PATH": os.environ.get("PATH", ""), "SOCKS_PROXY": "socks5://127.0.0.1:1080"},
        sandbox_tmp=sb.tmp_path,
        sandbox_home=home,
        extra_env={
            "SOCKS_PROXY": "socks5://127.0.0.1:1080",
            "HOME": str(tmp_path),
            "TEMP": str(tmp_path),
            "USERPROFILE": str(tmp_path),
        },
        cpu_only=True,
        strip_proxy_env=True,
    )
    assert "SOCKS_PROXY" not in clean
    assert "SOCKS_PROXY" in scrubbed
    assert clean["HOME"] == str(home)
    assert clean["TEMP"] == str(sb.tmp_path)
    assert clean["USERPROFILE"] == str(home)

    for bad_env in (
        {"MYPASS": "hunter2"},
        {"AUTHTOKEN": "abc123"},
        {"JWT_VAL": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.sig1234"},
        {"HF_ALT": "hf_" + ("x" * 24)},
        {"NOTE": "Bearer abcdefghijklmnop"},
    ):
        with pytest.raises(SandboxSecurityError):
            scrub_environment({}, sandbox_tmp=sb.tmp_path, sandbox_home=home, extra_env=bad_env)


def test_win32_suspended_job_blocks_child_and_cwd_hijack(manager: SandboxManager) -> None:
    if not IS_WINDOWS:
        pytest.skip("Win32 CREATE_SUSPENDED Job Object test")
    # Windows venv launchers spawn the base interpreter as a child process (2 PIDs);
    # use the direct base interpreter when verifying strict max_active_processes=1.
    direct_py = sys.executable
    if sys.prefix != sys.base_prefix:
        cand_py = Path(sys.base_prefix) / "python.exe"
        if cand_py.is_file():
            direct_py = str(cand_py)
    sb = manager.create_sandbox(budget=ResourceBudget(max_active_processes=1))
    # Dropping a bogus python.exe inside cwd must not hijack bare argv[0]='python'.
    manager.write_file(sb.sandbox_id, "python.exe", b"not_a_real_pe")
    if shutil.which("python"):
        rc_bare = manager.exec(sb.sandbox_id, ["python", "-c", "print('real_py')"])
        assert rc_bare.ok is True
        assert rc_bare.stdout.strip() == "real_py"
    rc_child = manager.exec(
        sb.sandbox_id,
        [
            direct_py,
            "-c",
            "import subprocess,sys; r=subprocess.run([sys.executable,'-c','print(1)'],capture_output=True); sys.exit(r.returncode)",
        ],
    )
    assert rc_child.memory_enforced == "win32_job_object"
    assert rc_child.ok is False

    # Receipt SHA-256 changes if stdout changes across runs with identical argv.
    rc1 = manager.exec(sb.sandbox_id, [direct_py, "-c", "import time; print(time.time_ns())"])
    rc2 = manager.exec(sb.sandbox_id, [direct_py, "-c", "import time; print(time.time_ns())"])
    assert rc1.ok is True and rc2.ok is True
    assert rc1.receipt_sha256 != rc2.receipt_sha256


def test_snapshot_fastpath_rejects_size_mismatch_and_manifest_tamper(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"x.txt": "12345"})
    snap = manager.snapshot(seed.sandbox_id)
    cl = manager.clone(snap.snapshot_id)
    # Simulate an out-of-band same-inode size mutation while staying read-only.
    target = cl.workspace_path / "x.txt"
    os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
    target.write_text("DIFFERENT_LEN_DATA", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)

    snap2 = manager.snapshot(cl.sandbox_id, label="size_check")
    # Size changed, so snapshot must NOT blindly trust the old digest.
    assert snap2.unique_blobs == 1
    assert manager.verify_snapshot_integrity(snap2.snapshot_id)["ok"] is True

    # Tampering total_bytes while preserving file entries fails verification.
    row = manager._conn.execute(
        "SELECT manifest_path FROM snapshots WHERE snapshot_id = ?", (snap2.snapshot_id,)
    ).fetchone()
    mpath = Path(str(row["manifest_path"]))
    os.chmod(mpath, stat.S_IREAD | stat.S_IWRITE)
    env_obj = json.loads(mpath.read_text(encoding="utf-8"))
    env_obj["manifest"]["total_bytes"] += 1
    mpath.write_text(json.dumps(env_obj), encoding="utf-8")
    with pytest.raises(SandboxIntegrityError):
        manager.verify_snapshot_integrity(snap2.snapshot_id)


def test_warm_acquire_ledger_latency_matches_handle_and_destroy_stats(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"a.txt": "1"})
    snap = manager.snapshot(seed.sandbox_id)
    pool = WarmPool(manager, snap.snapshot_id, capacity=1, auto_refill=False)
    pool.prewarm()
    wh = pool.acquire(label="w")
    ev = manager._conn.execute(
        "SELECT latency_ms FROM events WHERE sandbox_id = ? AND op = 'warm_acquire'",
        (wh.sandbox_id,),
    ).fetchone()
    assert abs(float(ev["latency_ms"]) - round(wh.provision_ms, 4)) < 1e-4
    manager.destroy(wh.sandbox_id)
    pool.close()
    summary = manager.ledger_summary()
    assert "destroy" in summary["latencies_ms"]


def test_warm_pool_fallback_triggers_async_refill(manager: SandboxManager) -> None:
    seed = manager.create_sandbox(files={"a.txt": "1"})
    snap = manager.snapshot(seed.sandbox_id)
    pool = WarmPool(manager, snap.snapshot_id, capacity=2, auto_refill=True)
    # Pool starts empty: acquire uses fallback clone and triggers async refill.
    h = pool.acquire(label="cold_fallback")
    assert h.from_warm_pool is False
    deadline = time.monotonic() + 3.0
    while pool.ready_count() < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pool.ready_count() == 2
    manager.destroy(h.sandbox_id)
    pool.close()
