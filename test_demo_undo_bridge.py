import codecs
import hashlib
import json
import os
from pathlib import Path
import unittest

from blood_sidecar import BloodPolicySidecar
from composable_sandbox import SandboxManager
from demo_undo_bridge import Hypothesis, HypothesisRunner, VERIFIER

import tempfile


class TestUndoBridge(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.manager = SandboxManager(Path(directory.name) / "lab")
        self.addCleanup(self.manager.purge_all_for_teardown)
        self.source = self.manager.create_sandbox(files={
            "data.txt": "1", "verify.py": VERIFIER, "raw.bin": bytes(range(256)),
        })
        self.runner = HypothesisRunner(self.manager, BloodPolicySidecar())

    def files(self):
        root = self.source.workspace_path
        return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def evaluate(self, *patches):
        report = json.loads(self.runner.run(self.source.sandbox_id, patches))
        for row in report["results"]:
            body = row.copy()
            receipt = body.pop("receipt_sha256")
            assert receipt == hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        return report

    def test_denied_before_fork(self):
        before = self.manager.ledger_summary()
        token = "sk-" + "x" * 16
        report = self.evaluate(Hypothesis("escape", "3", "../data.txt"),
                               Hypothesis("command", "docker run sample"),
                               Hypothesis("secret", token))
        assert len(report["results"]) == 3
        for row in report["results"]:
            assert row["status"] == "denied"
            assert not row["policy"]["allowed"] and row["policy"]["violations"]
        assert token not in json.dumps(report)
        assert self.manager.ledger_summary() == before

    def test_two_rollbacks(self):
        before = self.files()
        report = self.evaluate(Hypothesis("flat", "0"), Hypothesis("inverse", "-1"))
        assert report["winner"] is None
        assert len({r["branch"] for r in report["results"]}) == 2
        for row in report["results"]:
            assert row["status"] == "rolled_back" and row["exit_code"] == 1
            assert 0 < row["rollback_ms"] < 60
        assert self.manager.ledger_summary()["latencies_ms"]["rollback"]
        assert self.files() == before

    def test_commit(self):
        expected = self.files()
        expected[Path("data.txt")] = b"3"
        report = self.evaluate(Hypothesis("linear", "3"))
        row, = report["results"]
        assert row["status"] == "committed" and row["cpu_only"]
        if os.name == "nt":
            assert row["limits"] == "win32_job_object"
        assert report["baseline"]["score"] == 44
        assert row["score"] == 100 and report["gain"] == 56
        assert row["patch_sha256"] == hashlib.sha256(b"3").hexdigest()
        assert len(bytes.fromhex(row["exec_sha256"])) == 32
        assert self.files() == expected

    def test_best_pass_wins(self):
        report = self.evaluate(Hypothesis("best", "3"), Hypothesis("second", "2"))
        assert report["winner"] == "best"
        assert [r["score"] for r in report["results"]] == [100, 86]
        assert self.manager.read_file(self.source.sandbox_id, "data.txt") == b"3"


def test_hygiene():
    for path in (Path(__file__), Path(__file__).with_name("demo_undo_bridge.py")):
        data = path.read_bytes()
        assert not data.startswith(codecs.BOM_UTF8)
        assert not set(data.decode("utf-8")).intersection("\u2013\u2014")
